"""Telegram API helpers for channel access and logging."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import Application
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.copy.chat import chat_word_of
from singulr.domain.ban_taxonomy import BanCategory
from singulr.services.outbound import Destination, retry_seconds, sender
from singulr.services.waiting import mark_announced
from singulr.services.identity import (
    accounts_known_in_chat,
    find_linked_members,
    linked_accounts_for_user,
)
from singulr.copy.member import (
    ADMIN_APPROVED_DM,
    ADMIT_FAILED_DM,
    APPROVE_DM,
    PASSED_DM,
    PENDING_DM,
    REQUEST_GONE_DM,
    RESTRICTED_DM,
)

logger = logging.getLogger(__name__)


def _is_present(member) -> bool:
    """True when this chat member record is of someone in the chat."""
    if member.status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    ):
        return True
    return member.status == ChatMemberStatus.RESTRICTED and bool(member.is_member)


async def is_in_chat(app: Application, channel_id: int, user_id: int) -> bool:
    """True when the user is currently in the chat."""
    return _is_present(await app.bot.get_chat_member(chat_id=channel_id, user_id=user_id))


# A longer flood wait is not sat out before an approval: the caller reports the failure.
BEFORE_APPROVAL_MAX_WAIT_SECONDS = 5
BEFORE_APPROVAL_FLOOD_RETRIES = 2


async def is_in_chat_before_approving(app: Application, channel_id: int, user_id: int) -> bool:
    """``is_in_chat`` for the read ahead of an approval: a short flood wait is waited out.

    Failing on it would report an admission as failed though nothing was tried.
    """
    for _ in range(BEFORE_APPROVAL_FLOOD_RETRIES):
        try:
            return await is_in_chat(app, channel_id, user_id)
        except RetryAfter as flood:
            wait = retry_seconds(flood.retry_after)
            if wait > BEFORE_APPROVAL_MAX_WAIT_SECONDS:
                raise
            await asyncio.sleep(wait)
    return await is_in_chat(app, channel_id, user_id)


async def grant_access(app: Application, channel_id: int, user_id: int) -> None:
    """Admit the user; returns only when Telegram shows they are in the chat.

    A restriction is left as it is: the bot sets none, so an admin set it.
    """
    if await is_in_chat_before_approving(app, channel_id, user_id):
        return
    await app.bot.approve_chat_join_request(chat_id=channel_id, user_id=user_id)
    if not await is_in_chat(app, channel_id, user_id):
        raise BadRequest("Telegram does not show them as a member after the approval")


async def ban_member(app: Application, channel_id: int, user_id: int) -> None:
    """Permanently ban a user from the channel."""
    try:
        await app.bot.decline_chat_join_request(chat_id=channel_id, user_id=user_id)
    except TelegramError as exc:
        # No pending request is the normal case for an existing member.
        logger.info(
            "No join request declined for user %s in %s: %s", user_id, channel_id, exc
        )
    await app.bot.ban_chat_member(chat_id=channel_id, user_id=user_id)


async def channel_open_link(app: Application, channel_id: int) -> str | None:
    """Build a t.me link to open the channel when possible."""
    try:
        chat = await app.bot.get_chat(channel_id)
        if chat.username:
            return f"https://t.me/{chat.username}"
    except Exception:  # noqa: BLE001
        pass
    cid = str(channel_id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}"
    if cid.startswith("-"):
        return f"https://t.me/c/{cid[1:]}"
    return None


async def send_verification_dm(
    app: Application,
    user_id: int,
    verify_url: str,
    channel_name: str,
) -> None:
    """DM the user a one-time verification link."""
    # HTML, with every value escaped: chat titles may hold any character.
    text = (
        f"Finish joining <b>{escape(channel_name, quote=False)}</b>:\n\n"
        f'<a href="{escape(verify_url)}">Complete verification</a>\n\n'
        "If the link no longer works, send /verify to me here for a new one."
    )
    await app.bot.send_message(
        chat_id=user_id,
        text=text,
        parse_mode="HTML",
        disable_web_page_preview=False,
    )


async def _open_button(app: Application, channel_id: int | None) -> InlineKeyboardMarkup | None:
    link = await channel_open_link(app, channel_id) if channel_id else None
    if not link:
        return None
    word = await chat_word_of(app.bot, channel_id)
    return InlineKeyboardMarkup([[InlineKeyboardButton(f"Open {word}", url=link)]])


async def notify_user_result(
    app: Application,
    user_id: int,
    approved: bool,
    held: bool = False,
    *,
    channel_id: int | None = None,
) -> None:
    """Tell the user the verification outcome."""
    if approved:
        text = APPROVE_DM
    elif held:
        text = PENDING_DM
    else:
        text = RESTRICTED_DM
    # Telegram lets a bot message a join requester only until the request is processed
    # (see ChatJoinRequest.user_chat_id) unless the user started the bot, so this
    # courtesy message can fail right after an approve or a ban and must not break the flow.
    try:
        await app.bot.send_message(
            chat_id=user_id,
            text=text,
            reply_markup=await _open_button(app, channel_id) if approved else None,
        )
    except TelegramError as exc:
        logger.warning("Could not notify user %s: %s", user_id, exc)


async def notify_letting_in(
    app: Application,
    channel_id: int,
    user_id: int,
    *,
    by_admin: bool = False,
    with_link: bool = False,
) -> None:
    """Tell a join requester they are being let in, before the request is approved.

    Telegram lets a bot message a join requester only until the request is processed.
    """
    try:
        await app.bot.send_message(
            chat_id=user_id,
            text=ADMIN_APPROVED_DM if by_admin else PASSED_DM,
            reply_markup=await _open_button(app, channel_id) if with_link else None,
        )
    except TelegramError as exc:
        logger.warning("Could not notify user %s: %s", user_id, exc)


async def notify_request_gone(app: Application, user_id: int) -> None:
    """There is no join request to approve; Telegram may refuse this message."""
    try:
        await app.bot.send_message(chat_id=user_id, text=REQUEST_GONE_DM)
    except TelegramError as exc:
        logger.warning("Could not notify user %s: %s", user_id, exc)


async def notify_admit_failed(app: Application, user_id: int) -> None:
    """Follow up when the approval failed; Telegram may refuse this message."""
    try:
        await app.bot.send_message(chat_id=user_id, text=ADMIT_FAILED_DM)
    except TelegramError as exc:
        logger.warning("Could not notify user %s: %s", user_id, exc)


FINGERPRINT_DISPLAY_LEN = 18


def truncate_fingerprint_hash(fingerprint_hash: str) -> str:
    """Return a short fingerprint prefix for admin log messages."""
    if len(fingerprint_hash) <= FINGERPRINT_DISPLAY_LEN:
        return fingerprint_hash
    return f"{fingerprint_hash[:FINGERPRINT_DISPLAY_LEN]}..."


_RISK_FACTOR_LABELS: dict[str, str] = {
    "exact_fingerprint_match": "Device fingerprint matches a banned user",
    "exact_device_token_match": "Browser device token matches a banned user",
    "cleared_on_appeal": "Matches a ban that an approved appeal was about",
    "multi_account_fingerprint": "Another Telegram account already verified on this device",
    "ip_hash_match": "IP address matches an active ban",
    "device_profile_match": "Same kind of device as on a ban with this address",
    "shared_fingerprint_with_member": "Same device model as an admitted member",
    "rhythm_ranks_linked_ban": "Typing rhythm is closest to a linked banned user",
    "copied_typing_sample": "Typing sample copied from another account",
    **{
        f"other_community_ban:{category.value}": (
            f"Banned by another community: {category.value.replace('_', ' ')}"
        )
        for category in BanCategory
    },
    "low_confidence_fingerprint_match": (
        "Low-confidence device fingerprint resembles a banned user"
    ),
    "visitor_id_mismatch": "Device ID changed mid-session (possible swap)",
    "synthetic_keystrokes": "Typing pattern looks automated",
    "webdriver": "Automated browser detected (WebDriver)",
    "headless_ua": "Headless browser detected",
    "outer_dims_zero": "Browser window dimensions are zero",
    "network_reputation": "Flagged by shared network ban registry",
    "chain_unavailable": "On-chain registry unreachable — network check skipped",
    "ip_overlap": "IP address linked to a previously banned user",
    "watcher_match": "Writing style matches a banned user (Watcher)",
    "social_pending": "Social profile flagged for review",
    "env_anomaly": "Suspicious browser environment",
}

_AUTOMATION_SIGNAL_LABELS: dict[str, str] = {
    "webdriver": "Browser reports WebDriver automation flag",
    "headless_ua": "Headless browser user-agent",
    "zero_plugins": "No browser plugins reported",
    "single_language": "Only one browser language configured",
    "outer_dims_zero": "Browser window reports zero size",
    "software_renderer": "Software/VM graphics renderer",
    "synthetic_keystroke": "Unnaturally uniform typing rhythm",
    "too_fast_verify": "Typed the challenge faster than a human could",
}

_EVASION_SIGNAL_LABELS: dict[str, str] = {
    "ip_ban_match": "IP address matches an active ban",
    "device_profile_ban_match": "Same kind of device as on that ban",
    "moderate_keystroke_similarity": (
        "Same-device typing rhythm resembles a banned user"
    ),
    "shared_fingerprint_ban_match": "Device model matches a banned user's",
    "rhythm_ranks_linked_ban": "Typing rhythm is closest to a linked banned user",
    "ip_velocity": "Multiple Telegram accounts recently verified from this IP",
    "prior_blocks": (
        "Held or refused attempts from this device or one like it in other chats, "
        "by any account"
    ),
    "no_username": "Telegram account has no username",
    "no_profile_photo": "Telegram account has no profile photo",
}


def _automation_score_tier(score: float) -> str:
    """Qualify a 0-100 automation score for admins."""
    if score < 25:
        return "low"
    if score < 50:
        return "moderate"
    return "high"


def _registry_history_sentence(factor: str) -> str | None:
    """The ``registry_history:`` factor as sentences; None when it cannot be read."""
    parts = factor.split(":")
    latest = len(parts) == 7 and parts[-1] == "latest"
    if latest:
        parts.pop()
    try:
        _, *numbers, listed = parts
        bans, communities, lifted, lifted_communities = (int(value) for value in numbers)
        categories = [(name.replace("_", " "), int(count))
                      for name, count in (item.split("=") for item in listed.split(","))]
    except ValueError:
        return None

    def places(count: int, other: str = "") -> str:
        return f"{count} {other}{'community' if count == 1 else 'communities'}"

    named_categories = ", ".join(
        name if bans == 1 else f"{name} ×{count}" for name, count in categories
    )
    times = "once" if bans == 1 else f"{bans} times"
    read = " (only the latest entries were read)" if latest else ""
    text = (
        f"Shared registry{read}: banned {times} in {places(communities, 'other ')} "
        f"({named_categories})."
    )
    every = "Both" if bans == 2 else f"All {bans}"
    if bans == 1:
        return f"{text} That ban {'was lifted' if lifted else 'stands'}."
    if lifted == bans:
        return f"{text} {every} bans were lifted."
    if not lifted:
        return f"{text} {every} bans stand."
    standing = bans - lifted
    return (
        f"{text} {lifted} of those bans {'was' if lifted == 1 else 'were'} lifted, in "
        f"{places(lifted_communities)}; {standing} still {'stands' if standing == 1 else 'stand'}."
    )


def _humanize_risk_factor(factor: str) -> str | None:
    """Translate internal risk-factor code to admin-readable English.

    Returns None for factors rendered separately by _join_burst_context.
    """
    if factor in _RISK_FACTOR_LABELS:
        return _RISK_FACTOR_LABELS[factor]
    if factor.startswith("join_burst:"):
        return None
    if factor.startswith("registry_history:") and (
        sentence := _registry_history_sentence(factor)
    ):
        return sentence
    if factor.startswith("network_ban:"):
        parts = factor.split(":")
        if len(parts) == 3:
            category = parts[1].replace("_", " ")
            return f"Banned in another chat: {category} ({parts[2]})"
    if factor.startswith("prior_blocks:"):
        raw = factor.split(":", 1)[1]
        # The count is by fingerprint and covers holds and every account, so it says no more.
        return (
            "Attempts from this device or one like it, held or refused in other "
            f"protected chats, by any account ({raw}×)"
        )
    if factor.startswith("automation_signal:"):
        parts = factor.split(":")
        if len(parts) == 3:
            label = _AUTOMATION_SIGNAL_LABELS.get(
                parts[1], parts[1].replace("_", " ").capitalize()
            )
            return f"{label} ({parts[2]})"
    if factor.startswith("automation_score:"):
        raw = factor.split(":", 1)[1]
        try:
            score = float(raw)
        except ValueError:
            pass
        else:
            return (
                f"Bot/automation score: {score:.0f}/100 "
                f"({_automation_score_tier(score)})"
            )
    if factor.startswith("evasion_signal:"):
        parts = factor.split(":")
        if len(parts) == 3:
            label = _EVASION_SIGNAL_LABELS.get(
                parts[1], parts[1].replace("_", " ").capitalize()
            )
            return f"{label} ({parts[2]})"
    if factor.startswith("evasion_score:"):
        raw = factor.split(":", 1)[1]
        try:
            score = float(raw)
        except ValueError:
            pass
        else:
            return f"Ban-evasion evidence score: {score:.0f}/100"
    for prefix, label in (
        ("keystroke_similarity:", "Typing rhythm similarity to banned user"),
        ("stylometry_similarity:", "Writing style similarity to banned user"),
    ):
        if factor.startswith(prefix):
            raw = factor.split(":", 1)[1]
            try:
                return f"{label}: {float(raw):.0%}"
            except ValueError:
                pass
    return factor.replace("_", " ").capitalize()


def _join_burst_context(risk_factors: list[str]) -> str | None:
    """Human-readable join burst line when burst risk is present."""
    for factor in risk_factors:
        if not factor.startswith("join_burst:"):
            continue
        try:
            count = int(factor.split(":", 1)[1])
        except ValueError:
            continue
        settings = get_settings()
        return (
            f"Join burst: {count} joins in {settings.join_burst_window_seconds}s window "
            f"(threshold {settings.join_burst_threshold})"
        )
    return None


def _risk_score_from_factors(risk_factors: list[str]) -> float | None:
    """Extract the highest similarity score encoded in risk factor labels."""
    scores: list[float] = []
    for factor in risk_factors:
        if ":" not in factor:
            continue
        label, _, raw = factor.partition(":")
        if not label.endswith("_similarity"):
            continue
        try:
            scores.append(float(raw))
        except ValueError:
            continue
    return max(scores) if scores else None


# The most of a person's name or username that a card shows.
CARD_NAME_LENGTH = 64


def named(name: str | None, username: str | None) -> str:
    """A person on one line, as the cards name them; empty when nothing is known."""
    who = " ".join((name or "").split())[:CARD_NAME_LENGTH]
    if not username:
        return who
    handle = f"@{username[:CARD_NAME_LENGTH]}"
    return f"{who} ({handle})" if who else handle


def decision_line(
    headline: str, user_id: int, name: str | None, username: str | None, detail: str = ""
) -> str:
    """The log chat's one line about a decision."""
    who = named(name, username)
    who = f"{who}, user ID {user_id}" if who else f"user ID {user_id}"
    line = f"{headline}: {who}."
    return f"{line} {detail}" if detail else line


def _identity_lines(display_name: str | None, username: str | None) -> list[str]:
    """The lines of a card that name a person."""
    lines = []
    # A name is the joiner's own text: kept to one line, so it cannot pose as one of the card's.
    if display_name and (shown := " ".join(display_name.split())[:CARD_NAME_LENGTH]):
        lines.append(f"Display name: {shown}")
    if username:
        lines.append(f"Username: @{username[:CARD_NAME_LENGTH]}")
    return lines


def format_elevated_risk_body(
    *,
    user_id: int,
    reason: str,
    risk_factors: list[str] | None = None,
    display_name: str | None = None,
    username: str | None = None,
) -> str:
    """Build admin log body for elevated-risk verification holds."""
    factors = risk_factors or []
    lines = _identity_lines(display_name, username)
    lines += [
        f"User ID: {user_id}",
        f"Reason: {reason}",
    ]
    humanized = [h for f in factors if (h := _humanize_risk_factor(f)) is not None]
    if humanized:
        lines.append("Signals:")
        lines.extend(f"  • {h}" for h in humanized)
    burst_context = _join_burst_context(factors)
    if burst_context:
        lines.append(f"  • {burst_context}")
    risk_score = _risk_score_from_factors(factors)
    if risk_score is not None:
        lines.append(f"Risk score: {risk_score:.0%}")
    return "\n".join(lines)


def format_pending_review_body(
    *,
    user_id: int,
    reason: str,
    risk_factors: list[str] | None = None,
    matched_ban_id: int | None = None,
    ban_history: str | None = None,
    display_name: str | None = None,
    username: str | None = None,
) -> str:
    """Build ops channel body for pending ban-evasion review."""
    body = format_elevated_risk_body(
        user_id=user_id,
        reason=reason,
        risk_factors=risk_factors,
        display_name=display_name,
        username=username,
    )
    if matched_ban_id is not None:
        body = f"{body}\nMatched ban ID: {matched_ban_id}"
    if ban_history:
        body = f"{body}\n\nPrior bans:\n{ban_history}"
    return body


def format_ban_evasion_body(
    *,
    user_id: int,
    reason: str,
    risk_factors: list[str] | None = None,
    display_name: str | None = None,
    username: str | None = None,
) -> str:
    """Build admin log body for ban-evasion / auto-block events."""
    lines = _identity_lines(display_name, username)
    lines += [
        f"User ID: {user_id}",
        f"Reason: {reason}",
    ]
    factors = risk_factors or []
    signal_lines = [
        label
        for factor in factors
        if (label := _humanize_risk_factor(factor)) is not None
    ]
    if signal_lines:
        lines.append("Signals:")
        lines.extend(f"• {line}" for line in signal_lines)
    return "\n".join(lines)


def format_watcher_match_body(
    *,
    user_id: int,
    score: float,
    reason: str,
    ban_fingerprint: str,
) -> str:
    """Build admin log body for watcher stylometry matches."""
    return "\n".join(
        [
            f"User ID: {user_id}",
            f"Match score: {score:.0%}",
            f"Reason: {reason}",
            f"Ban fingerprint: {truncate_fingerprint_hash(ban_fingerprint)}",
        ]
    )


def _build_log_body(
    event_type: str,
    *,
    body: str | None,
    user_id: int | None,
    reason: str | None,
    risk_factors: list[str] | None,
    fingerprint_hash: str | None,
    match_score: float | None,
    ban_fingerprint: str | None,
    matched_ban_id: int | None = None,
    ban_history: str | None = None,
    display_name: str | None = None,
    username: str | None = None,
) -> str:
    """Resolve the message body for a log channel event."""
    if event_type == "ELEVATED_RISK" and user_id is not None:
        return format_elevated_risk_body(
            user_id=user_id,
            reason=reason or "",
            risk_factors=risk_factors,
            display_name=display_name,
            username=username,
        )
    if event_type == "PENDING_REVIEW" and user_id is not None:
        return format_pending_review_body(
            user_id=user_id,
            reason=reason or "",
            risk_factors=risk_factors,
            matched_ban_id=matched_ban_id,
            ban_history=ban_history,
            display_name=display_name,
            username=username,
        )
    if event_type in {"BAN_EVASION", "BLOCKED"} and user_id is not None:
        return format_ban_evasion_body(
            user_id=user_id,
            reason=reason or body or "",
            risk_factors=risk_factors,
            display_name=display_name,
            username=username,
        )
    if event_type == "WATCHER_MATCH" and user_id is not None and match_score is not None and ban_fingerprint:
        return format_watcher_match_body(
            user_id=user_id,
            score=match_score,
            reason=reason or "",
            ban_fingerprint=ban_fingerprint,
        )
    return body or ""


MAX_LINKED_ACCOUNTS = 10


async def notify_linked_accounts(
    app: Application,
    session: AsyncSession,
    channel_id: int,
    user_id: int,
    *,
    admin_ops_chat_id: int | None = None,
) -> None:
    """List members linked to a banned account in the alerts chat, for the admins to judge."""
    try:
        linked = await find_linked_members(session, user_id, channel_id)
        # The caller's connection is given back before anyone is messaged.
        await session.commit()
        if not linked:
            return
        lines = [f"🔗 Linked accounts of banned user {user_id}. They are still members:"]
        rows = []
        for account, username, link in linked[:MAX_LINKED_ACCOUNTS]:
            name = f" (@{username})" if username else ""
            lines.append(f"• {account}{name}: {link}")
            rows.append(
                [
                    InlineKeyboardButton(
                        f"Ban {account}", callback_data=f"ban_{channel_id}_{account}"
                    )
                ]
            )
        if len(linked) > MAX_LINKED_ACCOUNTS:
            lines.append(f"and {len(linked) - MAX_LINKED_ACCOUNTS} more")
        await send_to_admins(
            app,
            channel_id,
            "\n".join(lines),
            admin_ops_chat_id=admin_ops_chat_id,
            reply_markup=InlineKeyboardMarkup(rows),
        )
    except Exception as exc:  # noqa: BLE001 — the ban itself must never fail on this
        logger.warning("Could not list accounts linked to %s: %s", user_id, exc)


async def notify_user_denied(app: Application, user_id: int, reason: str) -> None:
    """Tell the user their join request was denied without detailed reasons."""
    _ = reason
    try:
        await app.bot.send_message(chat_id=user_id, text=RESTRICTED_DM)
    except TelegramError as exc:
        logger.warning("Could not notify user %s: %s", user_id, exc)


def _is_primary_channel(channel_id: int | None) -> bool:
    """True for the chat configured in settings; only it may use the global chats.

    No channel at all means a record older than channel scoping: the primary's.
    """
    return not channel_id or channel_id == get_settings().channel_id


async def _serves_another_community(chat_id: int, channel_id: int | None) -> bool:
    """True when this chat is, or is attached to, a different protected chat."""
    if not channel_id:
        return False
    from singulr.db import SessionLocal
    from singulr.models import ChatRole

    try:
        async with SessionLocal() as session:
            row = await session.get(ChatRole, chat_id)
    except Exception:  # noqa: BLE001 — DB unavailable; only the primary gets this far
        return False
    if row is None:
        return False
    owner = row.chat_id if row.role == "channel" else row.attached_channel_id
    return owner is not None and owner != channel_id


async def resolve_admin_ops_chat_id(
    channel_id: int,
    *,
    override: int | None = None,
) -> int | None:
    """Resolve ops chat from tenant attachment, override, env, or per-channel policy."""
    from singulr.db import SessionLocal

    try:
        from singulr.bot.chat_setup import get_ops_chat_for_channel

        async with SessionLocal() as session:
            ops = await get_ops_chat_for_channel(session, channel_id)
    except Exception:  # noqa: BLE001 — DB unavailable; fall through to env/policy
        ops = None
    if ops:
        return ops
    if override and not await _serves_another_community(override, channel_id):
        return override
    # Multi-tenant: any other chat's ops group comes only from its own
    # attachment — never the primary tenant's env/policy globals.
    if not _is_primary_channel(channel_id):
        return None
    ops = get_settings().admin_ops_chat_id
    if not ops:
        from singulr.services.channel_policy import get_effective_channel_policy

        async with SessionLocal() as session:
            policy = await get_effective_channel_policy(session, channel_id)
            ops = policy.admin_ops_chat_id
    if ops and await _serves_another_community(ops, channel_id):
        return None
    return ops


# Someone is waiting on these, or has to look: without an alerts chat they go to the
# installer in private.
_NEEDS_A_PERSON = frozenset(
    {
        "PENDING_REVIEW",
        "ADMIT_FAILED",
        "ELEVATED_RISK",
        "VERIFY_DM_FAILED",
        "STALE_JOIN_REQUESTS",
        "WATCHER_MATCH",
        "APPEAL",
        "UNBAN_FAILED",
    }
)
# The record of a ban (an automatic refusal, or an admin's): the installer is told of it
# without an alerts chat.
_BAN_RECORDS = frozenset({"BLOCKED", "BAN_EVASION", "BANNED"})
# Nobody is waiting on these, so only a few an hour are sent to an admin in private.
_INFORMATIONAL = frozenset({"ELEVATED_RISK", "JOIN_BURST", "WATCHER_MATCH"}) | _BAN_RECORDS
# A person is waiting to get in: a full queue drops these after the others.
_PERSON_WAITING = frozenset(
    {"PENDING_REVIEW", "ADMIT_FAILED", "VERIFY_DM_FAILED", "STALE_JOIN_REQUESTS", "APPEAL"}
)
# Alerts about one waiting person: delivering one means an admin has been told of them.
_ANNOUNCES_PERSON = frozenset({"PENDING_REVIEW", "ADMIT_FAILED", "VERIFY_DM_FAILED", "APPEAL"})
PRIVATE_ALERTS_PER_HOUR = 3
_ALERT_WINDOW_SECONDS = 3600
MAX_ADMINS_TRIED = 5
MAX_MESSAGE_LENGTH = 4096

# Held joiners get a card each up to this many in the window; then one digest counts them.
HELD_CARDS_BEFORE_DIGEST = 10
_HELD_WINDOW_SECONDS = 600

# Per protected chat: when private informational alerts went out, and how many did not.
_private_sent: dict[int, list[float]] = {}
_not_shown: dict[int, int] = {}
# Alerts that are retried until sent, so that each is counted as not shown only once.
_counted: set[tuple] = set()


@dataclass
class _HeldDigest:
    """The held joiners of one chat: recent cards, and the message counting the rest."""

    cards: list[float] = field(default_factory=list)
    last_held: float = 0.0
    # The people the digest counts.
    users: list[int] = field(default_factory=list)
    reasons: str = ""
    shown: int = 0
    # Chat, message and the private note in front of the text.
    message: tuple[int, int, str] | None = None
    # True while one send or edit is queued or in flight; later joiners share the next one.
    busy: bool = False
    result: asyncio.Future | None = None
    # Log chat lines of counted joiners, until it is known where their count landed. They
    # outlive start_over: a send still waiting then has not settled them.
    lines: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.users)

    def start_over(self) -> None:
        self.users = []
        self.reasons = ""
        self.shown = 0
        self.message = None


_held: dict[int, _HeldDigest] = {}


# How often one person's unsent link is alerted in one chat: the span of the daily link limit.
LINK_NOT_SENT_ALERT_SECONDS = 24 * 3600


@dataclass
class _LinkAlert:
    """The last 'link not sent' alert about one person in one chat."""

    at: float
    delivered: bool = False
    repeats: int = 0


_link_alerts: dict[tuple[int, int], _LinkAlert] = {}


async def alert_link_not_sent(app: Application, channel_id: int, user_id: int, body: str) -> None:
    """Alert the admins once; a person who keeps asking is only counted.

    One account can ask to join again and again, and each card waits in the same queue as
    the cards of real requests.
    """
    now = time.monotonic()
    key = (channel_id, user_id)
    for other, alert in list(_link_alerts.items()):
        if other != key and now - alert.at >= LINK_NOT_SENT_ALERT_SECONDS:
            del _link_alerts[other]
    last = _link_alerts.get(key)
    if last and now - last.at < LINK_NOT_SENT_ALERT_SECONDS:
        last.repeats += 1
        logger.info("No link for %s in %s again (%s)", user_id, channel_id, last.repeats)
        # The new request reset the mark, and the reminder would send what was held back.
        if last.delivered:
            await mark_announced(channel_id, [user_id])
        return
    body = f"{body}\nYou can also send /held to me: it has buttons to let them in without a check or to decline."
    if last and last.repeats:
        body = f"{body}\nRequests since the last alert about them: {last.repeats}"
    current = _link_alerts[key] = _LinkAlert(now)

    async def _done(sent_to: int | None) -> None:
        if sent_to is not None:
            current.delivered = True
        elif _link_alerts.get(key) is current:
            del _link_alerts[key]

    await log_to_ops_channel(
        app,
        "VERIFY_DM_FAILED",
        channel_id=channel_id,
        user_id=user_id,
        body=body,
        on_done=_done,
    )


def reset_private_alert_limits() -> None:
    """Forget the private alert counts and the held digests (tests)."""
    _private_sent.clear()
    _not_shown.clear()
    _counted.clear()
    _held.clear()
    _link_alerts.clear()
    sender.reset()


def move_alert_limits(old_id: int, new_id: int) -> None:
    """Carry a chat's alert counts and held digest over to its new id."""
    for counts in (_private_sent, _not_shown, _held):
        if old_id in counts:
            counts[new_id] = counts.pop(old_id)
    for once in [once for once in _counted if once[0] == old_id]:
        _counted.remove(once)
        _counted.add((new_id, *once[1:]))


def tell_in_private(bot, user_id: int, text: str) -> asyncio.Future:
    """Queue a message for one person's private chat and nowhere else."""

    async def _send() -> None:
        await bot.send_message(chat_id=user_id, text=text)

    async def route() -> AsyncIterator[Destination]:
        yield Destination(user_id, _send)
        logger.error("Could not tell %s in private", user_id)

    return sender.submit(user_id, route(), droppable=False)


def forget_held_digest(channel_id: int, user_id: int) -> None:
    """An admin has this person's card: stop counting them.

    The next held joiners get a new digest message, so that the admin notices it.
    """
    digest = _held.get(channel_id)
    if digest:
        if user_id in digest.users:
            digest.users.remove(user_id)
        digest.shown = 0
        digest.message = None


def send_to_chat(
    app: Application,
    chat_id: int,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
    on_done: Callable[[int | None], Awaitable[None]] | None = None,
    message_thread_id: int | None = None,
) -> asyncio.Future:
    """Queue a message for one chat and nowhere else."""

    async def _send() -> None:
        await app.bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            message_thread_id=message_thread_id,
        )

    async def route() -> AsyncIterator[Destination]:
        yield Destination(chat_id, _send)
        logger.error("Could not send a message to chat %s", chat_id)

    return sender.submit(chat_id, route(), droppable=False, on_done=on_done)


def _held_digest_text(count: int) -> str:
    people = "1 more person is held" if count == 1 else f"{count} more people are held"
    return f"{people}. They stay out until you decide. Send /held to go through them."


async def _send_not_shown_summary(app: Application, channel_id: int) -> None:
    """Say once how many informational alerts were left out."""
    count = _not_shown.pop(channel_id, 0)
    if count:
        await send_to_admins(
            app,
            channel_id,
            f"{count} more alerts were not shown in the last hour.\n"
            "To get all of them, add me to a group and pick Alerts group. "
            "That removes the limit.",
        )


async def _private_alert_allowed(app: Application, channel_id: int) -> bool:
    """False when this chat has had its few private informational alerts for the hour."""
    now = time.monotonic()
    recent = [t for t in _private_sent.get(channel_id, []) if now - t < _ALERT_WINDOW_SECONDS]
    _private_sent[channel_id] = recent
    if len(recent) < PRIVATE_ALERTS_PER_HOUR:
        await _send_not_shown_summary(app, channel_id)
        return True
    return False


def _count_not_shown(app: Application, channel_id: int, once: tuple | None) -> None:
    """Count an informational alert that could not be shown, for the hourly summary."""
    if once is not None:
        if (channel_id, *once) in _counted:
            return
        _counted.add((channel_id, *once))
    recent = _private_sent.get(channel_id)
    if channel_id not in _not_shown and app.job_queue and recent:

        async def _summarize(_context) -> None:
            await _send_not_shown_summary(app, channel_id)

        app.job_queue.run_once(
            _summarize, recent[0] + _ALERT_WINDOW_SECONDS - time.monotonic()
        )
    _not_shown[channel_id] = _not_shown.get(channel_id, 0) + 1


async def _is_no_longer_admin(app: Application, channel_id: int, user_id: int) -> bool:
    """True only when Telegram says so; an unreadable status changes nothing."""
    try:
        member = await app.bot.get_chat_member(channel_id, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.info("Could not check whether %s still administers %s: %s", user_id, channel_id, exc)
        return False
    return member.status in ("member", "restricted", "left", "kicked")


async def _private_recipients(
    app: Application, channel_id: int, installer: int
) -> AsyncIterator[int]:
    """The installer while still an admin, then the chat's other current human admins.

    At most MAX_ADMINS_TRIED in all. The list is read only if it is needed.
    """
    tried = 0
    if not await _is_no_longer_admin(app, channel_id, installer):
        yield installer
        tried = 1
    try:
        admins = await app.bot.get_chat_administrators(channel_id)
        others = [a.user.id for a in admins if not a.user.is_bot and a.user.id != installer]
    except Exception as exc:  # noqa: BLE001 — the log chat is still tried
        logger.info("Could not list the administrators of %s: %s", channel_id, exc)
        return
    for user_id in others[: MAX_ADMINS_TRIED - tried]:
        yield user_id


async def _installer_of(channel_id: int) -> tuple[int | None, str]:
    """The admin who set up this protected chat, and the chat's title."""
    from singulr.db import SessionLocal
    from singulr.models import ChatRole

    try:
        async with SessionLocal() as session:
            row = await session.get(ChatRole, channel_id)
    except Exception:  # noqa: BLE001 — DB unavailable; the log chat is still tried
        return None, ""
    if not row or row.role != "channel" or not row.assigned_by:
        return None, ""
    return row.assigned_by, row.title or str(channel_id)


async def send_to_admins(
    app: Application,
    channel_id: int,
    text: str,
    *,
    admin_ops_chat_id: int | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    dm_installer: bool = True,
    informational: bool = False,
    count_once: tuple | None = None,
    actor_id: int | None = None,
    droppable: bool = True,
    on_done: Callable[[int | None], Awaitable[None]] | None = None,
) -> asyncio.Future:
    """Queue for the alerts chat, else an admin in private, else the log chat.

    An informational alert over the private limit goes to the log chat, and is only
    counted when there is none. Returns at once; the future gets the chat that
    received it, or None.
    """

    async def _send(chat_id: int, note: str) -> None:
        await app.bot.send_message(
            chat_id=chat_id,
            text=(note + text)[:MAX_MESSAGE_LENGTH],
            reply_markup=reply_markup,
        )

    home, route = await _admin_route(
        app,
        channel_id,
        _send,
        admin_ops_chat_id=admin_ops_chat_id,
        dm_installer=dm_installer,
        informational=informational,
        count_once=count_once,
        actor_id=actor_id,
    )
    return sender.submit(home, route, droppable=droppable, on_done=on_done)


async def _admin_route(
    app: Application,
    channel_id: int,
    send: Callable[[int, str], Awaitable[None]],
    *,
    admin_ops_chat_id: int | None,
    dm_installer: bool = True,
    informational: bool = False,
    count_once: tuple | None = None,
    actor_id: int | None = None,
) -> tuple[int, AsyncIterator[Destination]]:
    """The chat an alert queues for first, and its fallback chain.

    Only the database is read here. Anything that asks Telegram happens inside the chain,
    which the sender walks in the background.
    """
    ops_chat = await resolve_admin_ops_chat_id(channel_id, override=admin_ops_chat_id)
    installer, title = await _installer_of(channel_id) if dm_installer else (None, "")
    log_chat = await resolve_log_chat_id(channel_id)
    # An admin who just pressed the button is not messaged about their own action.
    own_action = actor_id is not None and installer == actor_id
    if own_action:
        installer = None

    async def route() -> AsyncIterator[Destination]:
        if ops_chat:
            yield Destination(ops_chat, partial(send, ops_chat, ""))
        limited = False
        if installer:
            limited = informational and not await _private_alert_allowed(app, channel_id)
            if not limited:
                why = (
                    "I could not post in your alerts chat"
                    if ops_chat
                    else "there is no alerts chat"
                )
                note = f'For "{title}". You get this here because {why}.\n\n'
                # The place in the hour's limit is taken now, so that alerts queued for
                # other chats cannot all take the last one; given back if nobody gets it.
                slot = time.monotonic()
                if informational:
                    _private_sent.setdefault(channel_id, []).append(slot)
                async for admin in _private_recipients(app, channel_id, installer):
                    if admin == actor_id:
                        continue
                    yield Destination(admin, partial(send, admin, note))
                if informational and slot in _private_sent.get(channel_id, []):
                    _private_sent[channel_id].remove(slot)
        if log_chat and log_chat != ops_chat:
            yield Destination(log_chat, partial(send, log_chat, ""))
        if limited:
            _count_not_shown(app, channel_id, count_once)
            return
        if not own_action:
            logger.error("Nobody could be told about an alert for chat %s", channel_id)

    return ops_chat or installer or log_chat or channel_id, route()


async def _queue_held_digest(
    app: Application, channel_id: int, digest: _HeldDigest, admin_ops_chat_id: int | None
) -> None:
    """Queue the one send or edit. Joiners counted while it waits share the next one."""
    digest.busy = True
    attempted = digest.count
    previous = digest.message
    # Who the message that went through counted.
    delivered: list[int] = []

    async def _edit(chat_id: int, message_id: int, note: str) -> None:
        nonlocal attempted, delivered
        count = digest.count
        if count in (0, digest.shown):
            return
        attempted = count
        counted = digest.users[:count]
        try:
            await app.bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=note + _held_digest_text(count) + digest.reasons
            )
        except RetryAfter:
            raise
        except TelegramError as exc:
            # A network error is retried against the same message.
            if isinstance(exc, BadRequest) or not isinstance(exc, NetworkError):
                digest.message = None
            raise
        digest.shown = count
        delivered = counted

    async def _send(chat_id: int, note: str) -> None:
        nonlocal attempted, delivered
        count = digest.count
        if not count:
            return
        attempted = count
        counted = digest.users[:count]
        message = await app.bot.send_message(
            chat_id=chat_id, text=note + _held_digest_text(count) + digest.reasons
        )
        message_id = getattr(message, "message_id", None)
        if message_id is not None:
            digest.message = (chat_id, message_id, note)
        digest.shown = count
        delivered = counted

    try:
        home, fresh = await _admin_route(
            app, channel_id, _send, admin_ops_chat_id=admin_ops_chat_id
        )
    except BaseException:
        digest.busy = False
        raise

    async def route() -> AsyncIterator[Destination]:
        if previous:
            yield Destination(previous[0], partial(_edit, *previous))
        async for destination in fresh:
            yield destination

    async def _next(sent_to: int | None) -> None:
        if sent_to is not None:
            await mark_announced(channel_id, delivered)
        lines, digest.lines = digest.lines, []
        # A count in the log chat is the record itself: lines there would undo it.
        if lines and (sent_to is None or sent_to != await resolve_log_chat_id(channel_id)):
            for line in lines:
                await log_to_channel(app, "DECISION", line, channel_id=channel_id)
        digest.busy = False
        if digest.count > attempted:
            await _queue_held_digest(app, channel_id, digest, admin_ops_chat_id)

    digest.result = sender.submit(
        previous[0] if previous else home, route(), droppable=False, on_done=_next
    )


async def _digest_instead_of_card(
    app: Application,
    channel_id: int,
    admin_ops_chat_id: int | None,
    user_id: int | None,
    log_line: str | None,
    reason: str | None,
) -> tuple[bool, asyncio.Future | None]:
    """Whether this held joiner is only counted, and if so the send that shows the count."""
    now = time.monotonic()
    digest = _held.setdefault(channel_id, _HeldDigest())
    if now - digest.last_held >= _HELD_WINDOW_SECONDS:
        digest.start_over()
    digest.last_held = now
    digest.cards = [t for t in digest.cards if now - t < _HELD_WINDOW_SECONDS]
    if len(digest.cards) < HELD_CARDS_BEFORE_DIGEST:
        digest.cards.append(now)
        return False, None
    detail = " ".join((reason or "Manual review required").split())[:300]
    line = f"\n{user_id}: {detail}"
    # Keep room for the private header and count. Never overwrite a queued batch.
    if len((digest.reasons + line).encode("utf-16-le")) > 6000:
        digest = _held[channel_id] = _HeldDigest(cards=digest.cards, last_held=now)
    digest.reasons += line
    digest.users.append(user_id)
    if log_line:
        digest.lines.append(log_line)
    if not digest.busy:
        await _queue_held_digest(app, channel_id, digest, admin_ops_chat_id)
    return True, digest.result


def _announcing(
    channel_id: int,
    user_id: int,
    then: Callable[[int | None], Awaitable[None]] | None,
) -> Callable[[int | None], Awaitable[None]]:
    """A delivery callback that marks the person as announced, then runs `then`."""

    async def _done(sent_to: int | None) -> None:
        if sent_to is not None:
            await mark_announced(channel_id, [user_id])
        if then:
            await then(sent_to)

    return _done


def _recording(
    app: Application,
    channel_id: int,
    line: str,
    then: Callable[[int | None], Awaitable[None]] | None,
) -> Callable[[int | None], Awaitable[None]]:
    """A delivery callback that adds the log chat's line, unless the card landed there."""

    async def _done(sent_to: int | None) -> None:
        if sent_to is None or sent_to != await resolve_log_chat_id(channel_id):
            await log_to_channel(app, "DECISION", line, channel_id=channel_id)
        if then:
            await then(sent_to)

    return _done


async def log_to_ops_channel(
    app: Application,
    event_type: str,
    *,
    channel_id: int,
    admin_ops_chat_id: int | None = None,
    body: str | None = None,
    user_id: int | None = None,
    reason: str | None = None,
    risk_factors: list[str] | None = None,
    fingerprint_hash: str | None = None,
    matched_ban_id: int | None = None,
    ban_history: str | None = None,
    include_details_button: bool = False,
    match_score: float | None = None,
    ban_fingerprint: str | None = None,
    count_once: tuple | None = None,
    on_done: Callable[[int | None], Awaitable[None]] | None = None,
    appeal_id: int | None = None,
    display_name: str | None = None,
    username: str | None = None,
    log_line: str | None = None,
    actor_id: int | None = None,
    buttons: InlineKeyboardMarkup | None = None,
) -> asyncio.Future:
    """Queue a structured alert with optional Permit/Deny actions for the admins.

    Returns at once; the future gets the chat that received it, or None.
    """
    if event_type == "PENDING_REVIEW":
        only_counted, shown = await _digest_instead_of_card(
            app, channel_id, admin_ops_chat_id, user_id, log_line, reason
        )
        if only_counted:
            return shown
    if log_line:
        on_done = _recording(app, channel_id, log_line, on_done)
    if user_id and event_type in _ANNOUNCES_PERSON:
        on_done = _announcing(channel_id, user_id, on_done)
    message, keyboard = build_alert_card(
        event_type,
        channel_id=channel_id,
        body=body,
        user_id=user_id,
        reason=reason,
        risk_factors=risk_factors,
        fingerprint_hash=fingerprint_hash,
        matched_ban_id=matched_ban_id,
        ban_history=ban_history,
        include_details_button=include_details_button,
        match_score=match_score,
        ban_fingerprint=ban_fingerprint,
        appeal_id=appeal_id,
        display_name=display_name,
        username=username,
    )
    keyboard = buttons or keyboard
    # A cap or self-notification suppression must not erase the only ban record.
    if event_type in _BAN_RECORDS and not await resolve_log_chat_id(channel_id):
        actor_id = None
        informational = False
    else:
        informational = event_type in _INFORMATIONAL
    return await send_to_admins(
        app,
        channel_id,
        message,
        admin_ops_chat_id=admin_ops_chat_id,
        reply_markup=keyboard,
        dm_installer=event_type in _NEEDS_A_PERSON | _BAN_RECORDS,
        informational=informational,
        count_once=count_once,
        actor_id=actor_id,
        droppable=event_type not in (_PERSON_WAITING | _BAN_RECORDS),
        on_done=on_done,
    )


async def publish_ban(
    app: Application,
    channel_id: int,
    user_id: int,
    headline: str,
    reason: str,
    *,
    name: str | None = None,
    username: str | None = None,
    actor_id: int | None = None,
    buttons: InlineKeyboardMarkup | None = None,
) -> None:
    """Publish a ban to the alerts chat with its reason, and record it in the log chat.

    Without an alerts chat the installer is told, unless ``actor_id`` says they are the
    admin whose button made the ban. ``buttons`` go under the notice, not
    under the log chat's own line.
    """
    line = decision_line(headline, user_id, name, username, reason)
    try:
        await log_to_ops_channel(
            app,
            "BANNED",
            channel_id=channel_id,
            body=line,
            user_id=user_id,
            log_line=line,
            actor_id=actor_id,
            buttons=buttons,
        )
    except Exception:  # noqa: BLE001 — the ban is recorded: publishing is best-effort
        logger.exception("Could not publish the ban of user %s", user_id)


async def alert_failed_unbans(app: Application, failed: dict[int, list[int]]) -> None:
    """Tell each chat's admins which refused accounts are still banned there."""
    for channel_id, user_ids in failed.items():
        who = ", ".join(str(user_id) for user_id in user_ids)
        await log_to_ops_channel(
            app,
            "UNBAN_FAILED",
            channel_id=channel_id,
            body=(
                f"User ID {who}: refused only because of a ban that is now lifted, but I "
                "could not unban them. Check that I am an admin with the Ban Users right, then "
                "remove them from this chat's Removed users list."
            ),
        )


def build_alert_card(
    event_type: str,
    *,
    channel_id: int,
    body: str | None = None,
    user_id: int | None = None,
    reason: str | None = None,
    risk_factors: list[str] | None = None,
    fingerprint_hash: str | None = None,
    matched_ban_id: int | None = None,
    ban_history: str | None = None,
    include_details_button: bool = False,
    match_score: float | None = None,
    ban_fingerprint: str | None = None,
    appeal_id: int | None = None,
    display_name: str | None = None,
    username: str | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """The text and buttons of one admin alert."""
    prefix = {
        "PENDING_REVIEW": "⏳ PENDING REVIEW — action required",
        "BAN_EVASION": "🚫 BAN EVASION DETECTED",
        "BLOCKED": "🛑 BLOCKED",
        "ELEVATED_RISK": "⚠️ ELEVATED RISK — admitted",
        "ADMIT_FAILED": "⚠️ COULD NOT ADMIT — action required",
        "VERIFY_DM_FAILED": "⚠️ VERIFY LINK NOT SENT — action required",
        "JOIN_BURST": "📈 JOIN BURST",
        "STALE_JOIN_REQUESTS": "⏳ JOIN REQUESTS WAITING — action required",
        "WATCHER_MATCH": "👁 WATCHER MATCH — possible re-entry",
        "APPEAL": "✋ APPEAL — action required",
        "UNBAN_FAILED": "⚠️ STILL BANNED — action required",
    }.get(event_type, event_type)
    message_body = _build_log_body(
        event_type,
        body=body,
        user_id=user_id,
        reason=reason,
        risk_factors=risk_factors,
        fingerprint_hash=fingerprint_hash,
        match_score=match_score,
        ban_fingerprint=ban_fingerprint,
        matched_ban_id=matched_ban_id,
        ban_history=ban_history,
        display_name=display_name,
        username=username,
    )
    # The line about a ban names itself; it has no heading.
    message = message_body if event_type == "BANNED" else f"{prefix}\n\n{message_body}"
    keyboard = None
    rows: list[list[InlineKeyboardButton]] = []
    if user_id and event_type == "PENDING_REVIEW":
        rows.append(
            [
                InlineKeyboardButton("Approve", callback_data=f"permit_{channel_id}_{user_id}"),
                InlineKeyboardButton("Deny & Ban", callback_data=f"deny_{channel_id}_{user_id}"),
            ]
        )
    if user_id and event_type == "ADMIT_FAILED":
        rows.append(
            [InlineKeyboardButton("Approve (retry)", callback_data=f"permit_{channel_id}_{user_id}")]
        )
    if appeal_id and event_type == "APPEAL":
        target = f"{channel_id}_{appeal_id}"
        rows.append(
            [
                InlineKeyboardButton("Unban", callback_data=f"apl_ok_{target}"),
                InlineKeyboardButton("Keep ban", callback_data=f"apl_no_{target}"),
            ]
        )
    if user_id and event_type in {"ELEVATED_RISK", "WATCHER_MATCH"}:
        # The user is already in; the only action left is the existing ban flow.
        rows.append(
            [InlineKeyboardButton("Ban", callback_data=f"ban_{channel_id}_{user_id}")]
        )
    if user_id and include_details_button:
        rows.append(
            [InlineKeyboardButton("View Profile", callback_data=f"details_{channel_id}_{user_id}")]
        )
    if rows:
        keyboard = InlineKeyboardMarkup(rows)
    return message, keyboard


async def resolve_log_chat_id(channel_id: int | None) -> int | None:
    """The tenant's log chat, else, for the primary chat only, the global one."""
    settings = get_settings()
    log_chat = settings.log_channel_id if _is_primary_channel(channel_id) else None
    if channel_id:
        tenant_log = None
        try:
            from singulr.bot.chat_setup import get_log_chat_for_channel
            from singulr.db import SessionLocal

            async with SessionLocal() as session:
                tenant_log = await get_log_chat_for_channel(session, channel_id)
        except Exception:  # noqa: BLE001 — DB unavailable; fall back to global log channel
            tenant_log = None
        if tenant_log:
            log_chat = tenant_log
        elif log_chat and await _serves_another_community(log_chat, channel_id):
            log_chat = None
    return log_chat


async def log_to_channel(
    app: Application,
    event_type: str,
    body: str | None = None,
    *,
    channel_id: int | None = None,
    user_id: int | None = None,
    reason: str | None = None,
    risk_factors: list[str] | None = None,
    fingerprint_hash: str | None = None,
    match_score: float | None = None,
    ban_fingerprint: str | None = None,
) -> asyncio.Future:
    """Queue a structured alert for the tenant's log channel, else the global one.

    Returns at once; the future gets the log chat once it has the message, else None.
    """
    log_chat = await resolve_log_chat_id(channel_id)
    if not log_chat:
        nowhere = asyncio.get_running_loop().create_future()
        nowhere.set_result(None)
        return nowhere
    prefix = {
        "ELEVATED_RISK": "⚠️ ELEVATED RISK",
        "BAN_EVASION": "🚫 BAN EVASION",
        "IDENTITY_CHANGE": "🔄 IDENTITY CHANGED",
        "APPROVED": "✅ VERIFIED",
        "BLOCKED": "🛑 BLOCKED",
    }.get(event_type, event_type)
    message_body = _build_log_body(
        event_type,
        body=body,
        user_id=user_id,
        reason=reason,
        risk_factors=risk_factors,
        fingerprint_hash=fingerprint_hash,
        match_score=match_score,
        ban_fingerprint=ban_fingerprint,
    )
    # A decision's line names itself; it has no heading.
    message = message_body if event_type == "DECISION" else f"{prefix}\n\n{message_body}"
    keyboard = None
    if user_id and event_type == "ELEVATED_RISK":
        if channel_id:
            approve_cb = f"approve_{channel_id}_{user_id}"
            ban_cb = f"ban_{channel_id}_{user_id}"
        else:
            approve_cb = f"approve_{user_id}"
            ban_cb = f"ban_{user_id}"
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Approve", callback_data=approve_cb),
                    InlineKeyboardButton("Ban", callback_data=ban_cb),
                ]
            ]
        )
    async def _send() -> None:
        await app.bot.send_message(
            chat_id=log_chat,
            text=message,
            reply_markup=keyboard,
        )

    async def route() -> AsyncIterator[Destination]:
        yield Destination(log_chat, _send)
        logger.error("Could not log an event for chat %s", channel_id)

    return sender.submit(log_chat, route(), droppable=event_type not in _PERSON_WAITING)


async def format_admin_profile_details(
    app: Application,
    *,
    user_id: int,
    channel_id: int,
    risk_factors: list[str] | None = None,
    ban_history: str | None = None,
    social_summary: str | None = None,
    social_signals: list[str] | None = None,
    social_sources: list[str] | None = None,
) -> str:
    """Build expanded admin-only profile message."""
    lines = [f"User ID: {user_id}"]
    try:
        member = await app.bot.get_chat_member(channel_id, user_id)
        user = member.user
        if user.username:
            lines.append(f"Username: @{user.username}")
        name = " ".join(part for part in (user.first_name, user.last_name) if part)
        if name:
            lines.append(f"Display name: {name}")
    except Exception:  # noqa: BLE001
        pass
    try:
        from singulr.db import SessionLocal

        async with SessionLocal() as session:
            accounts = await linked_accounts_for_user(session, user_id)
            # An account this community has never seen is not named to it.
            accounts = await accounts_known_in_chat(session, accounts, channel_id, user_id)
    except Exception:  # noqa: BLE001 — card enrichment only
        accounts = [user_id]
    if len(accounts) > 1:
        others = ", ".join(str(a) for a in accounts if a != user_id)
        lines.append(f"Linked accounts: {len(accounts)} (also: {others})")
    if risk_factors:
        lines.append(f"Risk factors: {', '.join(risk_factors)}")
    if social_summary:
        lines.append(f"Social profile: {social_summary}")
    if social_signals:
        lines.append(f"Social signals: {', '.join(social_signals)}")
    if social_sources:
        lines.append(f"Sources: {', '.join(social_sources)}")
    if ban_history:
        lines.append(f"\nPrior bans:\n{ban_history}")
    return "\n".join(lines)


async def get_channel_title(app: Application, channel_id: int) -> str:
    """Fetch channel display name."""
    try:
        chat = await app.bot.get_chat(channel_id)
        return chat.title or "your community"
    except Exception:  # noqa: BLE001
        return "your community"
