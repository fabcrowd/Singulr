"""FastAPI routes for verification flow."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.services.moderation import account_lock
from singulr.services.waiting import checkpoint_decision
from singulr.api.security import require_admin_key

from singulr.bot.chat_setup import get_registered_channel_ids
from singulr.bot.handlers import (
    _bot_is_gone,
    apply_verification_decision,
    keep_for_admins,
    log_identity,
)
from singulr.bot.runtime import get_application
from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import get_session
from singulr.models import IPSession, Profile
from singulr.services.action_log import Action, person_name, record_action
from singulr.services.bans import record_ban as persist_ban
from singulr.services.client_ip import resolve_client_ip
from singulr.services.blockchain import ChainClient
from singulr.services.channel_policy import EffectivePolicy, get_effective_channel_policy
from singulr.services.hashing import (
    hash_device_profile,
    hash_device_token,
    hash_fingerprint,
    hash_ip,
    legacy_ip_hash,
)
from singulr.services.admission import record_admission
from singulr.services.copy_match import pattern_from_events
from singulr.services.keystroke import build_keystroke_profile
from singulr.services.matching import (
    Decision,
    MatchResult,
    ask_social_profile,
    check_known_bad,
)
from singulr.services.pattern_store import keep_pattern
from singulr.services.reverification import (
    MEMBER_STATUSES,
    STATUS_APPROVED,
    STATUS_HELD,
    STATUS_LEFT,
    get_profile,
    is_reverification_required,
)
from singulr.services.rate_limit import allow_precheck_for_token, allow_verify_request
from singulr.services.tokens import lookup_token, validate_token, claim_verification_token
from singulr.services.telegram_actions import channel_open_link, is_in_chat, publish_ban
from singulr.services.keystroke_validation import down_gap_cv, submit_body_too_large
from singulr.services.verify_ban import block_ban_taxonomy
from singulr.services.verify_session import (
    issue_challenge_secret,
    verify_challenge_proof,
)

class _NoEchoRoute(APIRoute):
    """Answer invalid bodies with 422 without echoing the input back.

    The default handler serializes the rejected input, which turns NaN or a lone
    surrogate into a 500.
    """

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def no_echo(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                detail = [
                    {"type": e["type"], "loc": list(e["loc"]), "msg": e["msg"]}
                    for e in exc.errors()
                ]
                raise HTTPException(status_code=422, detail=detail) from None

        return no_echo


router = APIRouter(prefix="/api", tags=["verify"], route_class=_NoEchoRoute)
_chain = ChainClient()
logger = logging.getLogger(__name__)

LINK_USED_TEXT = (
    "This link was already used. To get a new one, send /verify to the bot that sent you this link, in a private chat."
)
CHAT_NOT_PROTECTED_TEXT = (
    "This chat no longer uses this check, so the link does nothing. "
    "Nothing was decided about you."
)
# Longest values a real page sends, with room to spare. Stored columns hold 128.
MAX_ID_LENGTH = 128
MAX_PROOF_LENGTH = 128
MAX_RENDERER_LENGTH = 512
MAX_EVENT_FIELDS = 8
MAX_EVENT_TEXT_LENGTH = 32
# Page timings are milliseconds since the first key press.
MAX_EVENT_TIME_MS = 1e12
MAX_WPM = 10_000
_UNREAD = object()
_DECISION_SEVERITY = {
    Decision.APPROVE: 0,
    Decision.FLAG: 1,
    Decision.PENDING: 2,
    Decision.BLOCK: 3,
}


def _require_utf8(value: str | None) -> str | None:
    """Reject lone surrogates, which cannot be hashed or stored."""
    if value is not None:
        value.encode("utf-8")
    return value


MAX_DEVICE_NUMBER = 100_000
MAX_PIXEL_RATIO = 16
MAX_DEVICE_TEXT_LENGTH = 64


class DeviceProfile(BaseModel):
    """Values every browser on one machine reports alike; any of them may be hidden."""

    model_config = ConfigDict(extra="forbid")

    screen_w: float | None = Field(default=None, ge=0, le=MAX_DEVICE_NUMBER)
    screen_h: float | None = Field(default=None, ge=0, le=MAX_DEVICE_NUMBER)
    pixel_ratio: float | None = Field(default=None, ge=0, le=MAX_PIXEL_RATIO)
    color_depth: float | None = Field(default=None, ge=0, le=MAX_DEVICE_NUMBER)
    time_zone: str | None = Field(default=None, max_length=MAX_DEVICE_TEXT_LENGTH)
    platform: str | None = Field(default=None, max_length=MAX_DEVICE_TEXT_LENGTH)
    touch_points: float | None = Field(default=None, ge=0, le=MAX_DEVICE_NUMBER)

    _utf8 = field_validator("time_zone", "platform")(_require_utf8)


def _device_profile_hash(profile: DeviceProfile | None) -> str | None:
    """Hash the machine values, or None when absent or incomplete."""
    return hash_device_profile(profile.model_dump()) if profile else None


class PrecheckBody(BaseModel):
    """Pre-render chain and registry check."""

    token: str = Field(max_length=MAX_ID_LENGTH)
    visitor_id: str = Field(max_length=MAX_ID_LENGTH)
    request_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    fingerprint_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    device_token: str | None = Field(default=None, max_length=128)
    device_profile: DeviceProfile | None = None

    _utf8 = field_validator("token", "visitor_id", "request_id")(_require_utf8)


class EnvFlags(BaseModel):
    """Browser environment signals from verify.js."""

    webdriver: bool = False
    headless_ua: bool = False
    plugins_count: int | None = None
    languages_count: int | None = None
    webgl_renderer: str | None = Field(default=None, max_length=MAX_RENDERER_LENGTH)
    outer_dims_zero: bool = False


class SubmitBody(BaseModel):
    """Full verification submission."""

    token: str = Field(max_length=MAX_ID_LENGTH)
    visitor_id: str = Field(max_length=MAX_ID_LENGTH)
    request_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    fingerprint_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    device_token: str | None = Field(default=None, max_length=128)
    device_profile: DeviceProfile | None = None
    device_type: str = Field(pattern="^(mobile|desktop)$")
    capture_method: str = Field(
        default="key_events", pattern="^(key_events|input_timing)$"
    )
    typed_text: str = Field(default="", max_length=2048)
    keystrokes: list[dict[str, Any]] = Field(default_factory=list, max_length=500)
    wpm: float | None = Field(default=None, ge=0, le=MAX_WPM)
    error_count: int = 0
    privacy_accepted: bool = False
    env_flags: EnvFlags
    challenge_proof: str = Field(default="", max_length=MAX_PROOF_LENGTH)

    _utf8 = field_validator("token", "visitor_id", "request_id")(_require_utf8)

    @field_validator("challenge_proof")
    @classmethod
    def _ascii_proof(cls, value: str) -> str:
        if not value.isascii():
            raise ValueError("challenge_proof must be ASCII")
        return value

    @field_validator("keystrokes")
    @classmethod
    def _numeric_timings(cls, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for event in events:
            if len(event) > MAX_EVENT_FIELDS:
                raise ValueError("keystroke has too many fields")
            for key, value in event.items():
                too_long = isinstance(value, str) and len(value) > MAX_EVENT_TEXT_LENGTH
                if too_long or len(key) > MAX_EVENT_TEXT_LENGTH or isinstance(value, (dict, list)):
                    raise ValueError("keystroke fields must be short values")
            for name in ("down", "up", "flight"):
                value = event.get(name)
                if value is None:
                    continue
                # The range test also rejects NaN, infinity and oversized integers.
                if not isinstance(value, (int, float)) or not (
                    -MAX_EVENT_TIME_MS <= value <= MAX_EVENT_TIME_MS
                ):
                    raise ValueError(f"keystroke {name} must be a finite number")
        # The page reads one rising clock, so it cannot send any of these.
        last_down = 0
        for event in events:
            down, up, flight = (event.get(name) for name in ("down", "up", "flight"))
            if any(value is not None and value < 0 for value in (down, up, flight)):
                raise ValueError("keystroke timings must not be negative")
            if down is None:
                continue
            if up is not None and up < down:
                raise ValueError("keystroke up must not precede its down")
            if down < last_down:
                raise ValueError("keystroke down times must not go backwards")
            last_down = down
        return events


def _normalize_device_token(raw: str | None) -> str | None:
    """Accept durable localStorage tokens; reject empty/garbage values."""
    if not raw:
        return None
    token = raw.strip()
    if len(token) < 16 or len(token) > 128:
        return None
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
    if any(ch not in allowed for ch in token):
        return None
    return token


def _device_token_hash(raw: str | None) -> str | None:
    """Hash a validated device token, or None when absent."""
    token = _normalize_device_token(raw)
    return hash_device_token(token) if token else None


class InternalBanBody(BaseModel):
    """Request body for the internal ban endpoint."""

    telegram_user_id: int
    channel_id: int = 0
    reason: str = "admin_ban"


def _client_ip(request: Request) -> str:
    """Extract client IP from proxy headers or socket."""
    settings = get_settings()
    return resolve_client_ip(request, settings.trusted_proxy_ip_list)


def _enforce_verify_rate_limit(request: Request) -> None:
    """Raise 429 when the client IP exceeds the verify rate limit."""
    settings = get_settings()
    if not allow_verify_request(
        _client_ip(request),
        limit_per_minute=settings.verify_rate_limit_per_minute,
    ):
        raise HTTPException(status_code=429, detail="rate_limited")


def _is_fallback_visitor_id(visitor_id: str) -> bool:
    """True for the page's fallback id, which many people share."""
    return visitor_id.startswith("fb_")


def _allow_visitor_id_rebind(bound: str, visitor_id: str) -> bool:
    """Allow upgrading from fallback fingerprint visitor id to FingerprintJS id."""
    return _is_fallback_visitor_id(bound) and not _is_fallback_visitor_id(visitor_id)


def _reloaded_without_script(bound: str | None, visitor_id: str) -> bool:
    """True when the link is bound to a real id and the page now has only the fallback id."""
    return bool(bound) and _allow_visitor_id_rebind(visitor_id, bound)


class _ChainReads:
    """The chain as the rule check sees it, with each answer asked for only once.

    A submit asks before it claims the link, because the claim holds SQLite's write lock
    until the commit. A read that failed raises again, so it decides as it would have.
    """

    def __init__(self, chain: ChainClient) -> None:
        self._chain = chain
        self._answers: dict[tuple[str, str], tuple[Any, Exception | None]] = {}

    async def _read(self, name: str, fingerprint_hash: str) -> Any:
        key = (name, fingerprint_hash)
        if key not in self._answers:
            try:
                answer = await getattr(self._chain, name)(fingerprint_hash)
                self._answers[key] = (answer, None)
            except Exception as exc:  # noqa: BLE001 — raised again for the caller below
                self._answers[key] = (None, exc)
        value, error = self._answers[key]
        if error is not None:
            raise error
        return value

    async def is_banned(self, fingerprint_hash: str) -> bool:
        return await self._read("is_banned", fingerprint_hash)

    async def get_reputation(self, fingerprint_hash: str) -> dict[str, int]:
        return await self._read("get_reputation", fingerprint_hash)

    async def get_ban_history(self, fingerprint_hash: str) -> list[dict]:
        return await self._read("get_ban_history", fingerprint_hash)

    async def fetch(self, fingerprint_hash: str, *, reputation: bool) -> None:
        """Ask everything ``check_known_bad`` will ask about one fingerprint."""
        try:
            listed = await self.is_banned(fingerprint_hash)
            if listed:
                await self.get_ban_history(fingerprint_hash)
                # Asked about a listed fingerprint too, when the person was cleared on appeal.
                await self.get_reputation(fingerprint_hash)
            elif reputation and (await self.get_reputation(fingerprint_hash))["active_bans"] > 0:
                await self.get_ban_history(fingerprint_hash)
        except Exception:  # noqa: BLE001 — kept, and raised when the check asks
            pass


def _stronger(first: MatchResult, second: MatchResult) -> MatchResult:
    """The more severe of two outcomes; the first on a tie."""
    return max(first, second, key=lambda r: _DECISION_SEVERITY[r.decision])


def _too_fast_by_server_clock(token_row: Any) -> bool:
    """True when the submit follows the first precheck faster than anyone types."""
    started = token_row.first_precheck_at
    if started is None:
        return False
    elapsed = datetime.now(UTC) - started.replace(tzinfo=started.tzinfo or UTC)
    return elapsed < timedelta(milliseconds=get_settings().min_verify_elapsed_ms)


async def _openable_chat_link(channel_id: int, user_id: int) -> str | None:
    """The chat's link when it can work for this account, else None.

    A t.me/c/ link of a private chat leads nowhere for someone who is not in it.
    """
    app = get_application()
    if app is None:
        return None
    url = await channel_open_link(app, channel_id)
    if url is None or not url.startswith("https://t.me/c/"):
        return url
    try:
        return url if await is_in_chat(app, channel_id, user_id) else None
    except Exception as exc:  # noqa: BLE001
        logger.info("Could not check whether %s is in %s: %s", user_id, channel_id, exc)
        return None


async def _stale_link_detail(session: AsyncSession, token: str) -> dict[str, str]:
    """Payload for expired or already-used verification links."""
    row = await lookup_token(session, token)
    # No connection is held while Telegram is asked for the channel's link.
    await session.commit()
    detail: dict[str, str] = {
        "code": "link_expired",
        "message": "This verification link is no longer valid.",
    }
    if row is None:
        return detail
    if row.used:
        detail = {"code": "link_used", "message": LINK_USED_TEXT}
    channel_title = (row.join_channel_title or "").strip() or "the chat"
    detail["channel_title"] = channel_title
    channel_url = await _openable_chat_link(row.channel_id, row.telegram_user_id)
    if channel_url:
        detail["channel_url"] = channel_url
    return detail


async def _refuse_unprotected(session: AsyncSession, channel_id: int) -> None:
    """A link outlives its chat's setup: nobody is let into a chat nobody protects.

    A chat that removed the bot is left to the bot action, which says the request could
    not be completed.
    """
    if channel_id == get_settings().channel_id:
        return
    if channel_id not in await get_registered_channel_ids(session):
        # No connection is held while Telegram is asked.
        await session.commit()
        app = get_application()
        if app is not None and await _bot_is_gone(app, channel_id):
            return
        raise HTTPException(
            status_code=403,
            detail={"code": "chat_not_protected", "message": CHAT_NOT_PROTECTED_TEXT},
        )


async def _raise_link_expired(session: AsyncSession, token: str) -> None:
    """Raise HTTP 410 with channel context so the verify page can guide the user."""
    raise HTTPException(status_code=410, detail=await _stale_link_detail(session, token))


def _bind_precheck_visitor_id(token_row: Any, visitor_id: str) -> None:
    """Record or validate visitor_id on the token during precheck."""
    bound = token_row.bound_visitor_id
    if bound is None:
        token_row.bound_visitor_id = visitor_id
        return
    if bound == visitor_id:
        return
    if _allow_visitor_id_rebind(bound, visitor_id):
        token_row.bound_visitor_id = visitor_id
        return
    # A reloaded page sends the fallback id again first; keep the upgraded binding.
    if _allow_visitor_id_rebind(visitor_id, bound):
        return
    raise HTTPException(status_code=400, detail="visitor_id_mismatch")


async def _limited_token(session: AsyncSession, token: str, scope: str) -> Any:
    """Apply the rate limit that fits the request; return the link's row when it is valid.

    A valid link is limited by itself, so people behind one address do not limit each
    other. Anything else counts against the address, which stops link guessing.
    """
    token_row = await validate_token(session, token)
    if token_row:
        _enforce_token_rate_limit(f"{scope}{token}")
    return token_row


def _enforce_token_rate_limit(key: str) -> None:
    """Raise 429 when one link exceeds its own rate limit."""
    settings = get_settings()
    if not allow_precheck_for_token(
        key,
        limit_per_minute=settings.verify_precheck_per_token_per_minute,
    ):
        raise HTTPException(status_code=429, detail="rate_limited")


async def _notify_bot(payload: dict[str, Any]) -> str:
    """Apply Telegram bot action when verification completes."""
    app = get_application()
    if not app:
        # With a token, no application means the bot did not start: nobody was admitted.
        return "unavailable" if get_settings().bot_configured else payload["decision"]
    return await apply_verification_decision(
        app,
        decision=payload["decision"],
        telegram_user_id=int(payload["telegram_user_id"]),
        channel_id=int(payload["channel_id"]),
        reason=payload.get("reason", ""),
        risk_factors=payload.get("risk_factors"),
        fingerprint_hash=payload.get("fingerprint_hash"),
        admin_ops_chat_id=payload.get("admin_ops_chat_id"),
        matched_ban_id=payload.get("matched_ban_id"),
        display_name=payload.get("join_display_name"),
        username=payload.get("join_username"),
    )


async def _hand_off(payload: dict[str, Any], token_row: Any) -> str:
    """Give the decision to the bot; a failure leaves the request listed for the admins.

    The caller holds no database connection: the bot action opens its own.
    """
    try:
        outcome = await _notify_bot(
            {
                **payload,
                "join_display_name": token_row.join_display_name,
                "join_username": token_row.join_username,
            }
        )
        # With the bot running, this answer means it left the chat: nothing to list there.
        if outcome == "unavailable" and not get_application():
            # Nothing was done in Telegram, as after an error; the answer to the page stays.
            await _keep_request(token_row, payload["decision"])
        return outcome
    except Exception:  # noqa: BLE001 — the link is spent: the request must stay visible
        logger.exception("Bot action failed for user %s", payload["telegram_user_id"])
        return await _keep_request(token_row, payload["decision"])


def _request_facts(token_row: Any) -> SimpleNamespace:
    """What keeping a request needs, as plain values.

    Read them before a write: a refused one rolls the session back, and the link's row
    can then no longer be read.
    """
    return SimpleNamespace(
        channel_id=token_row.channel_id,
        telegram_user_id=token_row.telegram_user_id,
        join_display_name=token_row.join_display_name,
        join_username=token_row.join_username,
    )


async def _keep_request(token_row: Any, decision: str, *, write_row: bool = True) -> str:
    """List a spent link's request for the admins unless Telegram shows it was decided."""
    return await keep_for_admins(
        get_application(),
        token_row.channel_id,
        token_row.telegram_user_id,
        decision,
        token_row.join_display_name,
        token_row.join_username,
        evidence=getattr(token_row, "retry_evidence", None),
        write_row=write_row,
    )


def _decision_name(result: MatchResult) -> str:
    """Map matching engine decision to API and bot payload names."""
    if result.decision == Decision.BLOCK:
        return "block"
    if result.decision == Decision.PENDING:
        return "pending"
    if result.decision == Decision.FLAG:
        return "flag"
    return "approve"


def _decision_payload(
    *,
    decision: str,
    telegram_user_id: int,
    channel_id: int,
    policy: EffectivePolicy,
    result: MatchResult | None = None,
    fingerprint_hash: str | None = None,
) -> dict[str, Any]:
    """Build notify-bot payload with channel policy audit fields."""
    payload: dict[str, Any] = {
        "decision": decision,
        "telegram_user_id": telegram_user_id,
        "channel_id": channel_id,
        "security_preset": policy.security_preset,
    }
    if result:
        if result.reason:
            payload["reason"] = result.reason
        if result.risk_factors:
            payload["risk_factors"] = result.risk_factors
        if result.matched_ban_id is not None:
            payload["matched_ban_id"] = result.matched_ban_id
    if fingerprint_hash:
        payload["fingerprint_hash"] = fingerprint_hash
    if policy.admin_ops_chat_id:
        payload["admin_ops_chat_id"] = policy.admin_ops_chat_id
    return payload


def _log_verification_decision(
    *,
    telegram_user_id: int,
    channel_id: int,
    decision: str,
    policy: EffectivePolicy,
    source: str,
) -> None:
    """Record decision audit fields including effective security preset."""
    logger.info(
        "verification_decision source=%s user=%s channel=%s decision=%s security_preset=%s",
        source,
        telegram_user_id,
        channel_id,
        decision,
        policy.security_preset,
    )


def _combine_mismatch(submitted: MatchResult, bound: MatchResult) -> MatchResult:
    """Outcome when the visitor id changed: a ban hit denies, anything else holds."""
    worst = _stronger(submitted, bound)
    if worst.decision == Decision.BLOCK:
        return worst
    return replace(
        worst,
        decision=Decision.PENDING,
        reason=worst.reason
        if worst.decision == Decision.PENDING
        else "Visitor fingerprint mismatch",
        risk_factors=[*worst.risk_factors, "visitor_id_mismatch"],
    )


async def _deny(
    session: AsyncSession,
    token_row: Any,
    result: MatchResult,
    *,
    policy: EffectivePolicy,
    fingerprint_hash: str,
    ip_hash: str,
    device_token_hash: str | None,
    device_profile_hash: str | None,
    store_fingerprint: bool = True,
) -> None:
    """Persist the ban for a BLOCK result and tell the bot."""
    category, severity, ban_reason = block_ban_taxonomy(result)
    request = _request_facts(token_row)
    evidence = dict(
        reason=ban_reason,
        category=category,
        severity=severity,
        # Without a fingerprint the ban is stored for the account alone.
        fingerprint_hash=fingerprint_hash if store_fingerprint else None,
        ip_hash=ip_hash,
        device_token_hash=device_token_hash,
        device_profile_hash=device_profile_hash,
        username_snapshot=token_row.join_username,
        display_name_snapshot=token_row.join_display_name,
        names_are_current=True,
        further="exact_user_id_match" in result.risk_factors,
    )
    # Commit the spent link and retry data together, ahead of ban writes or Telegram calls.
    await checkpoint_decision(session, token_row, blocked=True, evidence=evidence)
    await session.commit()
    try:
        await persist_ban(
            session,
            telegram_user_id=request.telegram_user_id,
            channel_id=request.channel_id,
            **evidence,
        )
        await session.commit()
    except Exception:  # noqa: BLE001 — the link is spent: the request must stay visible
        logger.exception("Could not record the ban of user %s", request.telegram_user_id)
        await session.close()
        request.retry_evidence = evidence
        await _keep_request(request, "block")
        return
    payload = _decision_payload(
        decision="block",
        telegram_user_id=token_row.telegram_user_id,
        channel_id=token_row.channel_id,
        policy=policy,
        result=result,
        fingerprint_hash=fingerprint_hash,
    )
    await _hand_off(payload, token_row)


async def _store_profile(
    session: AsyncSession,
    token_row: Any,
    *,
    status: str,
    device_type: str,
    fingerprint_hash: str,
    device_token_hash: str | None,
    keystroke_profile: dict[str, Any],
    ip_hash: str,
    fingerprint_confidence: float | None,
    device_profile_hash: str | None = None,
    profile: Profile | None | object = _UNREAD,
) -> None:
    """Create or refresh the user's profile for one device type in the token's chat.

    ``profile`` is the stored row when the caller has just read it for this person,
    device type and chat. A held submission never overwrites a member's profile.
    """
    if profile is _UNREAD:
        profile = await get_profile(
            session,
            token_row.telegram_user_id,
            device_type=device_type,
            channel_id=token_row.channel_id,
        )
    if profile is None:
        profile = Profile(
            telegram_user_id=token_row.telegram_user_id,
            device_type=device_type,
            status=status,
        )
        session.add(profile)
    elif status == STATUS_HELD:
        if profile.status in MEMBER_STATUSES:
            return
        profile.status = STATUS_HELD
    elif is_reverification_required(profile) or profile.status in (
        STATUS_HELD,
        STATUS_LEFT,
        "banned",
    ):
        # "banned" here is left over from a ban that lapsed: the engine let them in.
        profile.status = STATUS_APPROVED
    if status == STATUS_HELD:
        profile.held_at = datetime.now(UTC)
    # A new check starts a new wait: no admin has been told about it yet.
    profile.announced_at = None
    profile.fingerprint_hash = fingerprint_hash
    profile.keystroke_profile = keystroke_profile
    profile.ip_hash = ip_hash
    profile.device_profile_hash = device_profile_hash
    profile.channel_id = token_row.channel_id
    profile.fingerprint_confidence = fingerprint_confidence
    profile.username_snapshot = token_row.join_username
    profile.display_name_snapshot = token_row.join_display_name
    if device_token_hash:
        profile.device_token_hash = device_token_hash
    await session.commit()


async def _withdraw_admission(
    session: AsyncSession,
    telegram_user_id: int,
    device_type: str,
    *,
    channel_id: int,
    previous_status: str | None,
    otherwise: str = STATUS_HELD,
) -> None:
    """Undo the approved status of a profile the bot did not admit.

    An admission that failed leaves an earlier member a member.
    """
    profile = await get_profile(
        session, telegram_user_id, device_type=device_type, channel_id=channel_id
    )
    if profile is None:
        return
    profile.status = previous_status if previous_status in MEMBER_STATUSES else otherwise
    if profile.status == STATUS_HELD:
        profile.held_at = datetime.now(UTC)
    await session.commit()


_BUSY_AFTER_SECONDS = get_settings().verify_busy_after_seconds


async def _ready_session(
    session: AsyncSession = Depends(get_session),
) -> AsyncSession:
    """A session that has its connection; 503 when a burst leaves none in time.

    Refused before anything is read or spent, so the page can simply try again.
    """
    try:
        async with asyncio.timeout(_BUSY_AFTER_SECONDS):
            await session.connection()
    except TimeoutError:
        logger.warning("No database connection in time: a verification request was refused")
        raise HTTPException(status_code=503, detail="busy", headers={"Retry-After": "5"})
    return session


@router.post("/verify/precheck")
async def precheck(
    body: PrecheckBody,
    request: Request,
    session: AsyncSession = Depends(_ready_session),
) -> dict[str, Any]:
    """Run ban checks before rendering the verification form."""
    token_row = await _limited_token(session, body.token, "")
    if not token_row:
        _enforce_verify_rate_limit(request)
        await _raise_link_expired(session, body.token)
    await _refuse_unprotected(session, token_row.channel_id)

    _bind_precheck_visitor_id(token_row, body.visitor_id)
    if token_row.first_precheck_at is None:
        token_row.first_precheck_at = datetime.now(UTC)

    fingerprint_hash = hash_fingerprint(body.visitor_id, body.request_id)
    client_ip = _client_ip(request)
    ip_hash = hash_ip(client_ip)
    device_token_hash = _device_token_hash(body.device_token)
    device_profile_hash = _device_profile_hash(body.device_profile)

    policy = await get_effective_channel_policy(session, token_row.channel_id)
    session.add(
        IPSession(
            ip_hash=ip_hash,
            telegram_user_id=token_row.telegram_user_id,
            channel_id=token_row.channel_id,
            action="opened",
            fingerprint_hash=fingerprint_hash,
            device_profile_hash=device_profile_hash,
            shared=policy.share_bans_to_network,
        )
    )
    await session.commit()

    async def _check(checked_hash: str, visitor_id: str) -> MatchResult:
        return await check_known_bad(
            session,
            _chain,
            telegram_user_id=token_row.telegram_user_id,
            fingerprint_hash=checked_hash,
            fingerprint_confidence=body.fingerprint_confidence,
            ip_hash=ip_hash,
            legacy_ip_hash=legacy_ip_hash(client_ip),
            channel_id=token_row.channel_id,
            policy=policy,
            token_row=token_row,
            device_token_hash=device_token_hash,
            device_profile_hash=device_profile_hash,
            fingerprint_weak=_is_fallback_visitor_id(visitor_id),
        )

    result = await _check(fingerprint_hash, body.visitor_id)
    checked_id = body.visitor_id
    bound_id = token_row.bound_visitor_id
    if _reloaded_without_script(bound_id, body.visitor_id):
        checked_id = bound_id
        fingerprint_hash = hash_fingerprint(bound_id, body.request_id)
        # The first check may have cached the name check: not held while the chain is read.
        await session.commit()
        result = _stronger(await _check(fingerprint_hash, bound_id), result)

    if result.decision == Decision.BLOCK:
        # Claiming the token spends the link, so the denial is recorded once.
        if await claim_verification_token(session, body.token):
            session.add(
                IPSession(
                    ip_hash=ip_hash,
                    telegram_user_id=token_row.telegram_user_id,
                    channel_id=token_row.channel_id,
                    action=result.decision.value,
                    fingerprint_hash=fingerprint_hash,
                    device_profile_hash=device_profile_hash,
                    shared=policy.share_bans_to_network,
                )
            )
            _log_verification_decision(
                telegram_user_id=token_row.telegram_user_id,
                channel_id=token_row.channel_id,
                decision=_decision_name(result),
                policy=policy,
                source="precheck",
            )
            await _deny(
                session,
                token_row,
                result,
                policy=policy,
                fingerprint_hash=fingerprint_hash,
                ip_hash=ip_hash,
                device_token_hash=device_token_hash,
                device_profile_hash=device_profile_hash,
                store_fingerprint=not _is_fallback_visitor_id(checked_id),
            )
        return {"allowed": False, "reason": "unavailable"}

    challenge_secret = issue_challenge_secret()
    token_row.verify_challenge_secret = challenge_secret
    await session.commit()

    return {
        "allowed": True,
        "sentence": VERIFICATION_SENTENCE,  # Older verification clients only.
        "minimum_wait_ms": get_settings().min_verify_elapsed_ms,
        "fingerprint_public_key": get_settings().fingerprint_public_key or None,
        "challenge_secret": challenge_secret,
    }


@router.post("/verify/submit")
async def submit(
    body: SubmitBody,
    request: Request,
    session: AsyncSession = Depends(_ready_session),
) -> dict[str, Any]:
    """Process verification, notify bot, and return decision."""
    token_row = await _limited_token(session, body.token, "submit:")
    if not token_row:
        _enforce_verify_rate_limit(request)
    if submit_body_too_large(body.model_dump()):
        raise HTTPException(status_code=413, detail="payload_too_large")
    if not body.privacy_accepted:
        raise HTTPException(status_code=400, detail="privacy_required")

    legacy = bool({"typed_text", "keystrokes"} & body.model_fields_set)
    if legacy and body.typed_text.strip() != VERIFICATION_SENTENCE:
        raise HTTPException(status_code=400, detail="sentence_mismatch")

    # Any timed event counts: phone keyboards can deliver only a few.
    if legacy and not any(event.get("down") is not None for event in body.keystrokes):
        raise HTTPException(status_code=400, detail="typing_required")

    if not token_row:
        await _raise_link_expired(session, body.token)
    await _refuse_unprotected(session, token_row.channel_id)

    if not verify_challenge_proof(
        token_row.verify_challenge_secret,
        body.challenge_proof,
        token=body.token,
        visitor_id=body.visitor_id,
    ):
        raise HTTPException(status_code=400, detail="challenge_invalid")

    policy = await get_effective_channel_policy(session, token_row.channel_id)
    reloaded = _reloaded_without_script(token_row.bound_visitor_id, body.visitor_id)
    visitor_mismatch = bool(
        token_row.bound_visitor_id
        and token_row.bound_visitor_id != body.visitor_id
        and not reloaded
    )
    if visitor_mismatch and policy.security_preset == "strict":
        raise HTTPException(status_code=400, detail="visitor_id_mismatch")

    # Timed before the chain is asked: a slow RPC must not make a fast script look slow.
    too_fast = _too_fast_by_server_clock(token_row)
    # Asked before the claim: from the claim to the commit the database is being written.
    chain_reads = _ChainReads(_chain)
    checked_ids = [body.visitor_id]
    if visitor_mismatch or reloaded:
        checked_ids.append(token_row.bound_visitor_id)
    for visitor_id in checked_ids:
        if not _is_fallback_visitor_id(visitor_id):
            await chain_reads.fetch(
                hash_fingerprint(visitor_id, body.request_id),
                reputation=policy.network_registry_mode != "off",
            )
    # The name check can call an outside service, so it is asked before the claim too, once.
    social_answer = await ask_social_profile(session, token_row, policy)
    # A fresh answer is cached on the link; committing it gives the write lock back.
    await session.commit()

    token_row = await claim_verification_token(session, body.token)
    if not token_row:
        await _raise_link_expired(session, body.token)

    fingerprint_hash = hash_fingerprint(body.visitor_id, body.request_id)
    client_ip = _client_ip(request)
    ip_hash = hash_ip(client_ip)
    device_token_hash = _device_token_hash(body.device_token)
    device_profile_hash = _device_profile_hash(body.device_profile)
    keystroke_profile = {}
    typing_pattern = None
    if legacy:
        keystroke_profile = build_keystroke_profile(
            body.keystrokes,
            body.device_type,
            wpm=body.wpm,
            error_count=body.error_count,
            capture_method=body.capture_method,
        )
        keystroke_profile["down_gap_cv"] = down_gap_cv(body.keystrokes)
        typing_pattern = pattern_from_events(body.keystrokes)
    env_flags = body.env_flags.model_dump()
    # Automation scoring discounts phone-normal signals (zero plugins,
    # single language), so it needs to know the device class.
    env_flags["device_type"] = body.device_type

    async def _check(checked_hash: str, visitor_id: str) -> MatchResult:
        return await check_known_bad(
            session,
            chain_reads,
            telegram_user_id=token_row.telegram_user_id,
            fingerprint_hash=checked_hash,
            fingerprint_confidence=body.fingerprint_confidence,
            ip_hash=ip_hash,
            legacy_ip_hash=legacy_ip_hash(client_ip),
            too_fast_by_server_clock=too_fast,
            keystroke_profile=keystroke_profile,
            typing_pattern=typing_pattern,
            env_flags=env_flags,
            channel_id=token_row.channel_id,
            policy=policy,
            token_row=token_row,
            device_token_hash=device_token_hash,
            device_profile_hash=device_profile_hash,
            fingerprint_weak=_is_fallback_visitor_id(visitor_id),
            social_answer=social_answer,
        )

    result = await _check(fingerprint_hash, body.visitor_id)
    checked_id = body.visitor_id
    if visitor_mismatch:
        bound_id = token_row.bound_visitor_id
        bound_hash = hash_fingerprint(bound_id, body.request_id)
        result = _combine_mismatch(result, await _check(bound_hash, bound_id))
    elif reloaded:
        # The first id stays the one on record; the fallback id is checked above.
        checked_id = token_row.bound_visitor_id
        fingerprint_hash = hash_fingerprint(checked_id, body.request_id)
        result = _stronger(await _check(fingerprint_hash, checked_id), result)

    session.add(
        IPSession(
            ip_hash=ip_hash,
            telegram_user_id=token_row.telegram_user_id,
            channel_id=token_row.channel_id,
            action=result.decision.value,
            fingerprint_hash=fingerprint_hash,
            device_profile_hash=device_profile_hash,
            shared=policy.share_bans_to_network,
        )
    )
    if typing_pattern is not None:
        await keep_pattern(
            session,
            typing_pattern,
            telegram_user_id=token_row.telegram_user_id,
            channel_id=token_row.channel_id,
        )
    if result.decision != Decision.BLOCK:
        await checkpoint_decision(session, token_row, blocked=False)
        await session.commit()

    decision_name = _decision_name(result)
    _log_verification_decision(
        telegram_user_id=token_row.telegram_user_id,
        channel_id=token_row.channel_id,
        decision=decision_name,
        policy=policy,
        source="submit",
    )

    if result.decision == Decision.BLOCK:
        await _deny(
            session,
            token_row,
            result,
            policy=policy,
            fingerprint_hash=fingerprint_hash,
            ip_hash=ip_hash,
            device_token_hash=device_token_hash,
            device_profile_hash=device_profile_hash,
        )
        return {"decision": "block"}

    held = result.decision == Decision.PENDING
    kept = _request_facts(token_row)
    try:
        previous = await get_profile(
            session,
            token_row.telegram_user_id,
            device_type=body.device_type,
            channel_id=token_row.channel_id,
        )
        previous_status = previous.status if previous else None
        await _store_profile(
            session,
            token_row,
            status=STATUS_HELD if held else STATUS_APPROVED,
            device_type=body.device_type,
            fingerprint_hash=fingerprint_hash,
            device_token_hash=device_token_hash,
            device_profile_hash=device_profile_hash,
            keystroke_profile=keystroke_profile,
            ip_hash=ip_hash,
            fingerprint_confidence=body.fingerprint_confidence,
            profile=previous,
        )
        # The bot action opens its own connections: this one is given back first.
        await session.commit()
    except Exception:  # noqa: BLE001 — the link is spent: the request must stay visible
        logger.exception("Could not store the check of user %s", kept.telegram_user_id)
        await session.close()
        # Nothing was stored, so nobody is admitted: an admin decides.
        return {"decision": await _keep_request(kept, "pending")}
    payload = _decision_payload(
        decision=decision_name,
        telegram_user_id=token_row.telegram_user_id,
        channel_id=token_row.channel_id,
        policy=policy,
        result=result,
    )
    if held:
        unavailable = await _hand_off(payload, token_row) == "unavailable"
        return {"decision": "unavailable" if unavailable else "pending"}

    # The engine admitted, but the user is only told so when Telegram admitted them.
    effective_decision = await _hand_off(payload, token_row)
    if effective_decision in ("pending", "block", "unavailable", "request_gone"):
        # Without a join request there is nothing to hold for an admin.
        gone = effective_decision == "request_gone"
        try:
            await _withdraw_admission(
                session,
                token_row.telegram_user_id,
                body.device_type,
                channel_id=token_row.channel_id,
                previous_status=previous_status
                if effective_decision in ("pending", "request_gone")
                else None,
                otherwise=STATUS_LEFT if gone else STATUS_HELD,
            )
        except Exception:  # noqa: BLE001 — not admitted: the request must stay visible
            logger.exception("Could not withdraw user %s", kept.telegram_user_id)
            await session.close()
            if not gone:
                # A "pending" answer, or no running bot: this hold already has its row.
                logged = effective_decision == "pending" or (
                    effective_decision == "unavailable" and not get_application()
                )
                await _keep_request(kept, "pending", write_row=not logged)
        return {"decision": effective_decision}

    try:
        await record_admission(
            session,
            _chain,
            telegram_user_id=token_row.telegram_user_id,
            channel_id=token_row.channel_id,
            policy=policy,
            fingerprint_hash=fingerprint_hash,
            device_token_hash=device_token_hash,
            publishable=not _is_fallback_visitor_id(checked_id),
        )
    except Exception:  # noqa: BLE001 — the person is in: the page must not show an error
        logger.exception("Could not record the admission of user %s", kept.telegram_user_id)
    return {"decision": "approve"}


@router.post("/internal/ban")
async def admin_ban(
    body: InternalBanBody,
    _: None = Depends(require_admin_key),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Record a ban from admin inline button."""
    async with account_lock(body.telegram_user_id):
        return await _ban_locked(body, session)


# What a ban reason typed by the operator must not carry into a chat: hashes, IP and
# phone numbers.
_PRIVATE_IN_REASON = re.compile(
    r"(?:0x)?[0-9a-fA-F]{16,}"
    r"|(?:\d{1,3}\.){3}\d{1,3}"
    r"|(?:[0-9a-fA-F]{0,4}:){2,}[0-9a-fA-F]{0,4}"
    r"|\+?\d[\d ().-]{5,}\d"
)


async def _publish_api_ban(
    body: InternalBanBody, who: tuple[str | None, str | None] | None = None
) -> None:
    """Tell the chat's admins of a ban made through the API."""
    app = get_application()
    # The operator's ban belongs to no one chat: the primary chat's admins are told.
    channel_id = body.channel_id or get_settings().channel_id
    reason = " ".join(_PRIVATE_IN_REASON.sub("[removed]", body.reason).split())[:200]
    if body.reason == "admin_ban" or not reason:
        detail = "No reason given."
    else:
        detail = f"Reason: {reason.replace('_', ' ').rstrip('.')}."
    if not app or not channel_id:
        # A global decision must never go to an unrelated tenant.
        notice = f"Operator ban for user ID {body.telegram_user_id}. {detail}"
        logger.info("%s", notice)
        operator = get_settings().admin_telegram_id
        if app and operator:
            try:
                await app.bot.send_message(chat_id=operator, text=notice)
            except Exception:  # noqa: BLE001 - the ban is already committed
                logger.warning("Could not notify the operator about the ban")
        return
    name, username = who or await log_identity(body.telegram_user_id, channel_id)
    await publish_ban(
        app,
        channel_id,
        body.telegram_user_id,
        "🚫 Banned by the person who runs this bot",
        detail,
        name=name,
        username=username,
    )


async def _ban_locked(body: InternalBanBody, session: AsyncSession) -> dict[str, Any]:
    who = await log_identity(
        body.telegram_user_id, body.channel_id or get_settings().channel_id
    )
    fingerprint_hash = await persist_ban(
        session,
        telegram_user_id=body.telegram_user_id,
        channel_id=body.channel_id,
        reason=body.reason,
    )
    await record_action(
        Action.BANNED,
        channel_id=body.channel_id,
        subject_id=body.telegram_user_id,
        subject_name=person_name(*who),
        actor_kind="operator",
        reason=_PRIVATE_IN_REASON.sub("[removed]", body.reason),
    )
    await _publish_api_ban(body, who)
    return {"ok": True, "fingerprint_hash": fingerprint_hash}
