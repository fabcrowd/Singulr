"""Standardized ban category and severity enums for local and network registry."""

from __future__ import annotations

from enum import Enum

# The reason rule R1 gives, so stored on the record a refusal for an existing ban writes.
EXISTING_BAN_REASON = "Known banned user ID"
# The reasons of R2 and R3: a record with one of them exists only because of the ban it matched.
DEVICE_TOKEN_BAN_REASON = "Known banned browser device token"
DEVICE_ADDRESS_BAN_REASON = "Known banned device fingerprint and IP address"
DEVICE_MATCH_REASONS = (DEVICE_TOKEN_BAN_REASON, DEVICE_ADDRESS_BAN_REASON)


class BanCategory(str, Enum):
    """Network-wide ban reason category."""

    SPAM = "spam"
    SOLICITATION = "solicitation"
    SCAM_FRAUD = "scam_fraud"
    HARASSMENT = "harassment"
    BOT_ABUSE = "bot_abuse"
    IMPERSONATION = "impersonation"
    NSFW = "nsfw"
    RAID_COORDINATION = "raid_coordination"
    BAN_EVASION = "ban_evasion"
    OTHER = "other"


class BanSeverity(str, Enum):
    """Ban severity tier affecting score weight and decay."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    PERMANENT = "permanent"
