"""Map Python ban taxonomy enums to on-chain BanRegistry ordinals."""

from __future__ import annotations

from singulr.domain.ban_taxonomy import BanCategory, BanSeverity

# Ordinals must match contracts/BanRegistry.sol enum order.
CATEGORY_TO_CHAIN: dict[BanCategory, int] = {
    BanCategory.SPAM: 0,
    BanCategory.SOLICITATION: 1,
    BanCategory.SCAM_FRAUD: 2,
    BanCategory.HARASSMENT: 3,
    BanCategory.BOT_ABUSE: 4,
    BanCategory.IMPERSONATION: 5,
    BanCategory.NSFW: 6,
    BanCategory.RAID_COORDINATION: 7,
    BanCategory.BAN_EVASION: 8,
    BanCategory.OTHER: 9,
}

SEVERITY_TO_CHAIN: dict[BanSeverity, int] = {
    BanSeverity.LOW: 0,
    BanSeverity.MEDIUM: 1,
    BanSeverity.HIGH: 2,
    BanSeverity.PERMANENT: 3,
}

CATEGORY_FROM_CHAIN: dict[int, BanCategory] = {v: k for k, v in CATEGORY_TO_CHAIN.items()}
SEVERITY_FROM_CHAIN: dict[int, BanSeverity] = {v: k for k, v in SEVERITY_TO_CHAIN.items()}

# BanRegistry.sol BanStatus enum order.
STATUS_FROM_CHAIN: dict[int, str] = {0: "active", 1: "overturned", 2: "expired"}


_MAX_UINT64 = 2**64 - 1


def channel_id_to_chain(channel_id: int) -> int:
    """Map a Telegram chat id to the contract's uint64 channelId.

    Telegram channel ids are negative (e.g. -1001234567890) but the registry
    stores uint64. The registry only needs a stable opaque identifier, so we
    store abs(channel_id). Collisions with positive chat ids are not a concern:
    only protected channels (always negative -100... ids) are written.

    This mapping is permanent registry data — never change it once a contract
    holds records.
    """
    encoded = abs(channel_id)
    if encoded > _MAX_UINT64:
        raise ValueError(f"channel id {channel_id} does not fit in uint64")
    return encoded


def category_to_chain(category: BanCategory | str) -> int:
    """Return uint8 category ordinal for the chain contract."""
    if isinstance(category, str):
        category = BanCategory(category)
    return CATEGORY_TO_CHAIN[category]


def severity_to_chain(severity: BanSeverity | str) -> int:
    """Return uint8 severity ordinal for the chain contract."""
    if isinstance(severity, str):
        severity = BanSeverity(severity)
    return SEVERITY_TO_CHAIN[severity]
