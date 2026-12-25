"""What happens after a person got in, however they were admitted."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from singulr.services.blockchain import ChainClient
from singulr.services.channel_policy import EffectivePolicy
from singulr.services.identity import resolve_identity


async def record_admission(
    session: AsyncSession,
    chain: ChainClient,
    *,
    telegram_user_id: int,
    channel_id: int,
    policy: EffectivePolicy,
    fingerprint_hash: str,
    device_token_hash: str | None,
    publishable: bool,
) -> None:
    """Only a person who got in is linked, and published on chain as a member.

    ``publishable`` is False for the fallback id, which many people share.
    """
    try:
        await resolve_identity(
            session,
            telegram_user_id=telegram_user_id,
            fingerprint_hash=fingerprint_hash,
            device_token_hash=device_token_hash,
        )
    finally:
        # They are in either way, so a failed identity write does not stop the publishing.
        # A community that keeps its bans private publishes nothing about its members either.
        shares = policy.network_registry_mode == "read_write" and policy.share_bans_to_network
        if publishable and shares:
            await chain.register_fingerprint(fingerprint_hash, channel_id)
