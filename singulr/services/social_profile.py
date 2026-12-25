"""Social profile scoring via Telegram-native heuristics and pluggable providers."""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import VerificationToken
from singulr.services.channel_policy import EffectivePolicy

logger = logging.getLogger(__name__)

SUSPICIOUS_USERNAME_PARTS = (
    "support",
    "official",
    "admin",
    "administrator",
    "helpdesk",
    "verify",
    "mod",
    "moderator",
)
DEFAULT_PENDING_SCORE_THRESHOLD = 40
# A role word alone: admitted with a note. A role word with a brand word: held.
ROLE_WORD_SCORE = 30
BRAND_ROLE_SCORE = 50
MIN_BRAND_WORD_LENGTH = 4

_CHUNK_RE = re.compile(r"[^\W_]+")
_BOUNDARY_RE = re.compile(
    r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[^\W\d])(?=\d)|(?<=\d)(?=[^\W\d])"
)
_LATIN_RE = re.compile(r"[A-Za-z]")
# Characters outside category Cf that also show nothing: the combining grapheme joiner,
# variation selectors, Khmer inherent vowels and the Hangul fillers.
_BLANK_RE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180d\u180f\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]"
)
# Cyrillic, then Greek, letters that read as the Latin letter below them.
_LOOK_ALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u043a\u043c\u0442\u0456\u0458\u0455\u0501\u051b\u051d\u04bb\u04cf"
    "\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0423\u0425\u0406\u0408\u0405"
    "\u03b1\u03bf\u03c1\u03bd\u03b9\u03ba"
    "\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7",
    "aeopcyxkmtijsdqwhl"
    "ABEKMHOPCTYXIJS"
    "aopvik"
    "ABEZHIKMNOPTYX",
)


class SocialProfileProviderError(Exception):
    """Raised when all configured social providers fail."""


@dataclass(frozen=True)
class SocialProfileContext:
    """Inputs for a single social profile analysis pass."""

    telegram_user_id: int
    channel_id: int
    username: str | None = None
    display_name: str | None = None
    language_code: str | None = None
    channel_title: str | None = None
    verify_token: str | None = None


@dataclass(frozen=True)
class SocialProfileResult:
    """Outcome of social profile analysis."""

    risk_score: int = 0
    hard_categories: list[str] = field(default_factory=list)
    soft_signals: list[str] = field(default_factory=list)
    summary: str = ""
    sources: list[str] = field(default_factory=list)
    # A source could not answer: the rest of the result is partial.
    source_failed: bool = False


def result_to_cache_dict(result: SocialProfileResult) -> dict[str, Any]:
    """Serialize a result for token-row cache storage."""
    return {
        "risk_score": result.risk_score,
        "hard_categories": list(result.hard_categories),
        "soft_signals": list(result.soft_signals),
        "summary": result.summary,
        "sources": list(result.sources),
    }


def result_from_cache_dict(data: dict[str, Any]) -> SocialProfileResult:
    """Deserialize a cached social profile result."""
    return SocialProfileResult(
        risk_score=int(data.get("risk_score", 0)),
        hard_categories=list(data.get("hard_categories") or []),
        soft_signals=list(data.get("soft_signals") or []),
        summary=str(data.get("summary") or ""),
        sources=list(data.get("sources") or []),
    )


def merge_social_results(*results: SocialProfileResult) -> SocialProfileResult:
    """Merge provider outputs into one combined result."""
    hard: list[str] = []
    soft: list[str] = []
    sources: list[str] = []
    summaries: list[str] = []
    score = 0
    for result in results:
        score = max(score, result.risk_score)
        for category in result.hard_categories:
            if category not in hard:
                hard.append(category)
        for signal in result.soft_signals:
            if signal not in soft:
                soft.append(signal)
        for source in result.sources:
            if source not in sources:
                sources.append(source)
        if result.summary:
            summaries.append(result.summary)
    return SocialProfileResult(
        risk_score=score,
        hard_categories=hard,
        soft_signals=soft,
        summary="; ".join(summaries),
        sources=sources,
        source_failed=any(result.source_failed for result in results),
    )


class SocialProfileProvider(Protocol):
    """Analyze a Telegram member for bot/impersonation and soft risk signals."""

    async def analyze(self, ctx: SocialProfileContext) -> SocialProfileResult:
        """Return social profile scoring for verify decisions."""


def _fold_mixed(match: re.Match[str]) -> str:
    """A word with a Latin letter in it, read as Latin; any other word unchanged."""
    word = match.group()
    return word.translate(_LOOK_ALIKES) if _LATIN_RE.search(word) else word


def _spellings(text: str) -> set[str]:
    """The text as written and as it looks to a reader."""
    compatible = unicodedata.normalize("NFKC", text)
    visible = "".join(
        char for char in _BLANK_RE.sub("", compatible) if unicodedata.category(char) != "Cf"
    )
    # An invisible character can stand between two words or inside one, so both readings count.
    return {text, *(_CHUNK_RE.sub(_fold_mixed, form) for form in (compatible, visible))}


def _words(value: str | None) -> set[str]:
    """Lowercase whole words, also split on case and digit boundaries."""
    words: set[str] = set()
    for text in _spellings(value or ""):
        for chunk in _CHUNK_RE.findall(text):
            words.add(chunk.lower())
            words.update(part.lower() for part in _BOUNDARY_RE.split(chunk) if part)
    return words


def _first_role_word(words: set[str]) -> str | None:
    """The first role word present, in the order the list declares them."""
    return next((part for part in SUSPICIOUS_USERNAME_PARTS if part in words), None)


def _joined_role_word(words: set[str], brands: set[str]) -> str | None:
    """A role word written together with a brand word, as one whole word."""
    return next(
        (
            role
            for role in SUSPICIOUS_USERNAME_PARTS
            if any(brand + role in words or role + brand in words for brand in brands)
        ),
        None,
    )


class TelegramNativeProvider:
    """Heuristic scoring from Telegram-visible profile fields only."""

    async def analyze(self, ctx: SocialProfileContext) -> SocialProfileResult:
        """Apply local rules; Tier 1 never emits hard categories."""
        soft_signals: list[str] = []
        score = 0

        if not ctx.username:
            soft_signals.append("no_username")
            score = max(score, 25)

        username_words = _words(ctx.username)
        display_words = _words(ctx.display_name)
        # A handle often runs the whole title together.
        whole_titles = {
            "".join(_CHUNK_RE.findall(text)).lower() for text in _spellings(ctx.channel_title or "")
        }
        brand_words = {
            word
            for word in _words(ctx.channel_title) | whole_titles
            if len(word) >= MIN_BRAND_WORD_LENGTH and word not in SUSPICIOUS_USERNAME_PARTS
        }
        role_found = False
        joined_found = False
        for field_name, words in (("username", username_words), ("display_name", display_words)):
            joined = _joined_role_word(words, brand_words)
            role = _first_role_word(words) or joined
            if role:
                soft_signals.append(f"{field_name}_{role}_pattern")
                score = max(score, ROLE_WORD_SCORE)
                role_found = True
                joined_found = joined_found or joined is not None

        if not ctx.display_name or not ctx.display_name.strip():
            soft_signals.append("empty_display_name")
            score = max(score, 20)

        if joined_found or (role_found and brand_words & (username_words | display_words)):
            soft_signals.append("display_name_brand_overlap")
            score = max(score, BRAND_ROLE_SCORE)

        if not soft_signals:
            return SocialProfileResult(sources=["telegram_native"])

        summary = f"Telegram heuristics: {', '.join(soft_signals)}"
        return SocialProfileResult(
            risk_score=score,
            soft_signals=soft_signals,
            summary=summary,
            sources=["telegram_native"],
        )


class MockSocialProfileProvider:
    """Test provider driven by env MOCK_SOCIAL_HARD_USER_IDS."""

    async def analyze(self, ctx: SocialProfileContext) -> SocialProfileResult:
        settings = get_settings()
        hard_ids = {int(x) for x in settings.mock_social_hard_user_ids.split(",") if x.strip()}
        soft_ids = {int(x) for x in settings.mock_social_soft_user_ids.split(",") if x.strip()}
        if ctx.telegram_user_id in hard_ids:
            return SocialProfileResult(
                risk_score=95,
                hard_categories=["bot_abuse"],
                summary="Mock: high-confidence bot signals",
                sources=["mock"],
            )
        if ctx.telegram_user_id in soft_ids:
            return SocialProfileResult(
                risk_score=55,
                soft_signals=["suspicious_username"],
                summary="Mock: elevated social risk",
                sources=["mock"],
            )
        return SocialProfileResult()


class CompositeSocialProfileProvider:
    """Run multiple providers and merge their results."""

    def __init__(self, providers: list[SocialProfileProvider]) -> None:
        self._providers = providers

    async def analyze(self, ctx: SocialProfileContext) -> SocialProfileResult:
        """Merge all provider results, marking a partial one; raise when every provider fails."""
        if not self._providers:
            return SocialProfileResult()
        merged = SocialProfileResult()
        errors = 0
        for provider in self._providers:
            try:
                merged = merge_social_results(merged, await provider.analyze(ctx))
            except SocialProfileProviderError:
                errors += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("social provider %s failed: %s", type(provider).__name__, exc)
                errors += 1
        if errors == len(self._providers):
            raise SocialProfileProviderError("all social providers failed")
        # The profile rules cannot fail, so the all-failed case above never covers a broken
        # blocklist or service by itself.
        return replace(merged, source_failed=True) if errors else merged


def get_composite_provider(policy: EffectivePolicy | None = None) -> CompositeSocialProfileProvider:
    """Build the active provider stack from settings and channel policy."""
    from singulr.services.social_blocklist import BlocklistProvider
    from singulr.services.social_external import ExternalApiProvider

    settings = get_settings()
    providers: list[SocialProfileProvider] = [TelegramNativeProvider()]

    if settings.social_blocklist_path.strip():
        providers.append(BlocklistProvider(settings.social_blocklist_path))

    if (
        policy is not None
        and policy.social_external_api_enabled
        and settings.social_api_url.strip()
    ):
        providers.append(
            ExternalApiProvider(
                url=settings.social_api_url.strip(),
                api_key=settings.social_api_key,
                timeout_seconds=settings.social_api_timeout_seconds,
            )
        )

    if settings.social_profile_provider == "mock":
        providers.append(MockSocialProfileProvider())
    return CompositeSocialProfileProvider(providers)


def get_social_profile_provider(policy: EffectivePolicy | None = None) -> CompositeSocialProfileProvider:
    """Factory for backward-compatible call sites."""
    return get_composite_provider(policy)


async def _find_token_for_cache(
    session: AsyncSession,
    ctx: SocialProfileContext,
) -> VerificationToken | None:
    """Resolve the token row used for social profile caching."""
    if ctx.verify_token:
        return await session.scalar(
            select(VerificationToken).where(VerificationToken.token == ctx.verify_token)
        )
    return await session.scalar(
        select(VerificationToken)
        .where(
            VerificationToken.telegram_user_id == ctx.telegram_user_id,
            VerificationToken.channel_id == ctx.channel_id,
        )
        .order_by(VerificationToken.created_at.desc())
        .limit(1)
    )


async def get_cached_social_profile(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    channel_id: int,
    verify_token: str | None = None,
) -> SocialProfileResult | None:
    """Return cached social analysis for a verify session if present."""
    ctx = SocialProfileContext(
        telegram_user_id=telegram_user_id,
        channel_id=channel_id,
        verify_token=verify_token,
    )
    token_row = await _find_token_for_cache(session, ctx)
    if token_row and token_row.social_profile_cache:
        return result_from_cache_dict(token_row.social_profile_cache)
    return None


async def analyze_social_profile(
    session: AsyncSession,
    ctx: SocialProfileContext,
    *,
    policy: EffectivePolicy,
    token_row: VerificationToken | None = None,
    refresh: bool = False,
) -> SocialProfileResult:
    """Run social analysis with token-row cache and fail-mode policy."""
    if not policy.social_profiling_enabled:
        return SocialProfileResult()

    if token_row is None:
        token_row = await _find_token_for_cache(session, ctx)

    if not refresh and token_row and token_row.social_profile_cache:
        logger.info(
            "social_profile_analyze cache_hit=1 duration_ms=0 user_id=%s channel_id=%s",
            ctx.telegram_user_id,
            ctx.channel_id,
        )
        return result_from_cache_dict(token_row.social_profile_cache)

    started = time.perf_counter()
    try:
        result = await get_composite_provider(policy).analyze(ctx)
    except SocialProfileProviderError:
        duration_ms = int((time.perf_counter() - started) * 1000)
        logger.warning(
            "social_profile_analyze provider_error=1 duration_ms=%s user_id=%s",
            duration_ms,
            ctx.telegram_user_id,
        )
        if policy.social_api_fail_mode == "fail_closed":
            raise
        return SocialProfileResult(summary="Social check unavailable", source_failed=True)

    duration_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "social_profile_analyze cache_hit=0 duration_ms=%s sources=%s user_id=%s",
        duration_ms,
        ",".join(result.sources) or "none",
        ctx.telegram_user_id,
    )

    if token_row is not None and not result.source_failed:
        token_row.social_profile_cache = result_to_cache_dict(result)
        token_row.social_analyzed_at = datetime.now(UTC)
        await session.flush()

    return result
