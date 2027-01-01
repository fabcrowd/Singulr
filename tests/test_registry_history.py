"""The shared registry's record of bans and unbans is put in front of the admins."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.api.verify import _ChainReads
from singulr.db import SessionLocal
from singulr.domain.ban_taxonomy import BanCategory
from singulr.domain.chain_mapping import channel_id_to_chain
from singulr.models import Ban
from singulr.services.channel_policy import EffectivePolicy
from singulr.services.chat_migration import forget_moves, move_chat
from singulr.services.matching import Decision, MatchResult, check_known_bad
from singulr.services.telegram_actions import (
    _humanize_risk_factor,
    format_elevated_risk_body,
    format_pending_review_body,
)
from singulr.services.verify_ban import block_ban_taxonomy

CHAT = -1001000000001
OLD_CHAT = -4000001
OTHER = -1002000000002
THIRD = -1003000000003
FP = "0x" + "ab" * 32
LIFTED_REASON = "Earlier bans in other communities, all lifted"
NETWORK_REASON = "Network history from other chats requires review"


def _entry(chat: int, category: str = "spam", status: str = "overturned") -> dict:
    return {
        "category": category,
        "severity": "high",
        "status": status,
        "channel_id": channel_id_to_chain(chat),
        "banned_at": 1,
    }


def _policy(preset: str = "balanced", mode: str = "read") -> EffectivePolicy:
    return EffectivePolicy(
        channel_id=CHAT,
        security_preset=preset,
        ban_evasion_auto_deny_threshold=0.92,
        local_similarity_flag_threshold=0.85,
        network_registry_mode=mode,
        share_bans_to_network=False,
        network_auto_reject_categories=["scam_fraud", "raid_coordination"],
        instant_ban_categories=["impersonation", "bot_abuse"],
        social_profiling_enabled=False,
        social_api_fail_mode="fail_open",
        social_pending_score_threshold=40,
        social_external_api_enabled=False,
        admin_ops_chat_id=None,
        automation_flag_mode="flag",
        ai_pending_score_threshold=50,
    )


def _chain(history: list[dict] | None = None, *, listed: bool = False) -> MagicMock:
    chain = MagicMock()
    chain.is_banned = AsyncMock(return_value=listed)
    active = 1 if listed else 0
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": active})
    chain.get_ban_history = AsyncMock(return_value=history or [])
    return chain


async def _check(
    session: AsyncSession, chain, *, preset: str = "balanced", mode: str = "read", **extra
):
    return await check_known_bad(
        session,
        chain,
        telegram_user_id=555,
        fingerprint_hash=FP,
        ip_hash=None,
        channel_id=CHAT,
        policy=_policy(preset, mode),
        **extra,
    )


def _history_factors(result) -> list[str]:
    return [f for f in result.risk_factors if f.startswith("registry_history:")]


@pytest.mark.asyncio
async def test_factor_counts_bans_communities_and_lifts(db_session: AsyncSession) -> None:
    """Counts cover other communities only; categories come most frequent first, then by name."""
    history = [
        _entry(OTHER, "spam", "overturned"),
        _entry(OTHER, "scam_fraud", "active"),
        _entry(THIRD, "scam_fraud", "active"),
        _entry(THIRD, "other", "expired"),
        _entry(CHAT, "spam", "overturned"),
    ]
    result = await _check(db_session, _chain(history, listed=True))

    assert _history_factors(result) == [
        "registry_history:4:2:1:1:scam_fraud=2,other=1,spam=1"
    ]


@pytest.mark.asyncio
async def test_own_entries_under_both_ids_are_left_out(app_db) -> None:
    await move_chat(OLD_CHAT, CHAT)
    forget_moves()

    async with SessionLocal() as session:
        mixed = await _check(
            session, _chain([_entry(CHAT), _entry(OLD_CHAT), _entry(OTHER)])
        )
        own_only = await _check(session, _chain([_entry(CHAT), _entry(OLD_CHAT)]))

    assert _history_factors(mixed) == ["registry_history:1:1:1:1:spam=1"]
    assert _history_factors(own_only) == []
    assert own_only.decision == Decision.APPROVE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preset, decision",
    [("open", Decision.FLAG), ("balanced", Decision.PENDING)],
)
async def test_a_listed_fingerprint_decides_as_before_and_shows_the_record(
    db_session: AsyncSession, preset: str, decision: Decision
) -> None:
    chain = _chain([_entry(OTHER, status="active")], listed=True)

    result = await _check(db_session, chain, preset=preset)

    assert (result.decision, result.reason) == (decision, NETWORK_REASON)
    assert "network_ban:spam:high" in result.risk_factors
    assert _history_factors(result) == ["registry_history:1:1:0:0:spam=1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
async def test_lifted_bans_admit_with_a_note_at_every_preset(
    db_session: AsyncSession, preset: str
) -> None:
    chain = _chain([_entry(OTHER), _entry(THIRD)])

    result = await _check(db_session, chain, preset=preset)

    assert (result.decision, result.reason) == (Decision.FLAG, LIFTED_REASON)
    assert _history_factors(result) == ["registry_history:2:2:2:2:spam=2"]


@pytest.mark.asyncio
async def test_a_standing_entry_is_never_called_lifted(db_session: AsyncSession) -> None:
    """The registry can change between the listed check and the history read."""
    chain = _chain([_entry(OTHER, status="active"), _entry(THIRD)])

    result = await _check(db_session, chain)

    assert _history_factors(result) == ["registry_history:2:2:1:1:spam=2"]
    assert (result.decision, result.reason) != (Decision.FLAG, LIFTED_REASON)
    assert result.decision == Decision.APPROVE


@pytest.mark.asyncio
async def test_the_lifted_note_does_not_hide_an_address_match(db_session: AsyncSession) -> None:
    ban = Ban(
        telegram_user_id=777,
        channel_id=CHAT,
        fingerprint_hash="0x" + "cd" * 32,
        ip_hash="0x" + "ef" * 32,
        reason="spam",
    )
    db_session.add(ban)
    await db_session.commit()

    result = await check_known_bad(
        db_session,
        _chain([_entry(OTHER), _entry(THIRD)]),
        telegram_user_id=555,
        fingerprint_hash=FP,
        ip_hash=ban.ip_hash,
        channel_id=CHAT,
        policy=_policy(),
    )

    assert (result.decision, result.reason, result.matched_ban_id) == (
        Decision.FLAG,
        "IP address matches a recent ban",
        ban.id,
    )
    assert _history_factors(result) == ["registry_history:2:2:2:2:spam=2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read, mark", [(49, ""), (50, ":latest")])
async def test_a_full_history_read_is_marked_as_the_latest_only(
    db_session: AsyncSession, read: int, mark: str
) -> None:
    result = await _check(db_session, _chain([_entry(OTHER)] * read))

    assert _history_factors(result) == [f"registry_history:{read}:1:{read}:1:spam={read}{mark}"]


@pytest.mark.asyncio
async def test_own_entries_still_count_toward_a_full_read(db_session: AsyncSession) -> None:
    result = await _check(db_session, _chain([_entry(CHAT)] * 3 + [_entry(OTHER)] * 47))

    assert _history_factors(result) == ["registry_history:47:1:47:1:spam=47:latest"]


@pytest.mark.parametrize("category", ["impersonation", "bot_abuse"])
def test_a_registry_count_does_not_choose_the_ban_category(category: str) -> None:
    result = MatchResult(Decision.BLOCK, "r", [f"registry_history:1:1:1:1:{category}=1"])

    assert block_ban_taxonomy(result)[0] == BanCategory.OTHER


def test_another_communitys_ban_factor_still_chooses_the_category() -> None:
    result = MatchResult(Decision.BLOCK, "r", ["other_community_ban:impersonation"])

    assert block_ban_taxonomy(result)[0] == BanCategory.IMPERSONATION


@pytest.mark.asyncio
async def test_no_history_changes_nothing(db_session: AsyncSession) -> None:
    chain = _chain()

    result = await _check(db_session, chain)

    chain.get_ban_history.assert_awaited_once_with(FP)
    assert result.decision == Decision.APPROVE
    assert _history_factors(result) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"mode": "off"}, {"fingerprint_weak": True}])
async def test_history_is_not_asked_when_the_registry_was_not(
    db_session: AsyncSession, extra: dict
) -> None:
    chain = _chain([_entry(OTHER)])

    result = await _check(db_session, chain, **extra)

    chain.get_ban_history.assert_not_awaited()
    assert result.decision == Decision.APPROVE


@pytest.mark.asyncio
async def test_an_unreadable_history_decides_nothing(db_session: AsyncSession) -> None:
    chain = _chain()
    chain.get_ban_history = AsyncMock(side_effect=RuntimeError("rpc"))

    result = await _check(db_session, chain)

    chain.get_ban_history.assert_awaited_once()
    assert result.decision == Decision.APPROVE
    assert _history_factors(result) == []


@pytest.mark.asyncio
async def test_fetch_answers_the_history_of_an_unlisted_fingerprint(
    db_session: AsyncSession,
) -> None:
    chain = _chain([_entry(OTHER)])
    reads = _ChainReads(chain)

    await reads.fetch(FP, reputation=True)
    chain.get_ban_history.assert_awaited_once_with(FP)
    result = await _check(db_session, reads)

    assert result.decision == Decision.FLAG
    chain.get_ban_history.assert_awaited_once()


@pytest.mark.parametrize(
    "factor, sentence",
    [
        (
            "registry_history:3:2:1:1:scam_fraud=2,spam=1",
            "Shared registry: banned 3 times in 2 other communities (scam fraud ×2, spam ×1). "
            "1 of those bans was lifted, in 1 community; 2 still stand.",
        ),
        (
            "registry_history:2:1:2:1:spam=2",
            "Shared registry: banned 2 times in 1 other community (spam ×2). "
            "Both bans were lifted.",
        ),
        (
            "registry_history:3:2:3:2:spam=3",
            "Shared registry: banned 3 times in 2 other communities (spam ×3). "
            "All 3 bans were lifted.",
        ),
        (
            "registry_history:1:1:1:1:spam=1",
            "Shared registry: banned once in 1 other community (spam). That ban was lifted.",
        ),
        (
            "registry_history:1:1:0:0:spam=1",
            "Shared registry: banned once in 1 other community (spam). That ban stands.",
        ),
        (
            "registry_history:2:2:0:0:bot_abuse=1,spam=1",
            "Shared registry: banned 2 times in 2 other communities (bot abuse ×1, spam ×1). "
            "Both bans stand.",
        ),
        (
            "registry_history:4:3:2:2:spam=4",
            "Shared registry: banned 4 times in 3 other communities (spam ×4). "
            "2 of those bans were lifted, in 2 communities; 2 still stand.",
        ),
        (
            "registry_history:2:1:1:1:spam=2",
            "Shared registry: banned 2 times in 1 other community (spam ×2). "
            "1 of those bans was lifted, in 1 community; 1 still stands.",
        ),
        (
            "registry_history:50:3:50:3:spam=50:latest",
            "Shared registry (only the latest entries were read): banned 50 times in 3 other "
            "communities (spam ×50). All 50 bans were lifted.",
        ),
    ],
)
def test_the_factor_reads_as_sentences(factor: str, sentence: str) -> None:
    assert _humanize_risk_factor(factor) == sentence


@pytest.mark.parametrize(
    "factor",
    [
        "registry_history:1:1",
        "registry_history:x:1:0:0:spam=1",
        "registry_history:1:1:0:0:spam",
        "registry_history:1:1:0:0:spam=1:oldest",
        "registry_history:1:1:0:0:spam=1:latest:latest",
        "registry_history:1:1:0:0:latest",
    ],
)
def test_a_malformed_factor_reads_like_an_unknown_one(factor: str) -> None:
    assert _humanize_risk_factor(factor) == factor.replace("_", " ").capitalize()


@pytest.mark.parametrize("body", [format_elevated_risk_body, format_pending_review_body])
def test_the_sentence_is_on_the_card(body) -> None:
    text = body(user_id=1, reason="r", risk_factors=["registry_history:1:1:1:1:spam=1"])

    assert "banned once in 1 other community (spam). That ban was lifted." in text
