"""Map verification block results to structured ban taxonomy."""

from __future__ import annotations

from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.services.matching import MatchResult


def block_ban_taxonomy(result: MatchResult) -> tuple[BanCategory, BanSeverity, str]:
    """Choose category and severity for an auto-ban from a match result."""
    reason_lower = result.reason.lower()
    # The registry's counts name categories of other communities' records, lifted ones too.
    factors = " ".join(
        f for f in result.risk_factors if not f.startswith("registry_history:")
    ).lower()

    for factor in result.risk_factors:
        if factor.startswith("social_hard:"):
            category_value = factor.split(":", 1)[1]
            try:
                return BanCategory(category_value), BanSeverity.HIGH, result.reason
            except ValueError:
                pass

    if "impersonation" in reason_lower or "impersonation" in factors:
        return BanCategory.IMPERSONATION, BanSeverity.HIGH, result.reason
    if "bot" in reason_lower or "bot_abuse" in factors:
        return BanCategory.BOT_ABUSE, BanSeverity.HIGH, result.reason
    if "evasion" in reason_lower or result.matched_ban_id is not None:
        return BanCategory.BAN_EVASION, BanSeverity.HIGH, result.reason
    if "scam" in reason_lower or "fraud" in reason_lower:
        return BanCategory.SCAM_FRAUD, BanSeverity.PERMANENT, result.reason

    return BanCategory.OTHER, BanSeverity.MEDIUM, result.reason
