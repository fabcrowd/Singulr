"""Verification decision engine and known-bad registry checks."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum

from sqlalchemy import Row, Select, and_, func, not_, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.domain.ban_taxonomy import (
    DEVICE_ADDRESS_BAN_REASON,
    DEVICE_TOKEN_BAN_REASON,
    EXISTING_BAN_REASON,
    BanSeverity,
)
from singulr.domain.chain_mapping import channel_id_to_chain
from singulr.models import (
    AppealClearance,
    Ban,
    BanDeviceToken,
    ChatFormerId,
    IPSession,
    Profile,
    VerificationToken,
)
from singulr.services.automation_score import (
    compute_automation_signals,
    resolve_automation_outcome,
)
from singulr.services.blockchain import (
    BAN_HISTORY_LIMIT,
    ChainClient,
    ChainUnavailableError,
)
from singulr.services.chat_scope import chat_values, of_this_chat
from singulr.services.evasion_score import compute_evasion_signals
from singulr.services.channel_policy import (
    DEFAULT_INSTANT_BAN_CATEGORIES,
    DEFAULT_NETWORK_AUTO_REJECT,
    EffectivePolicy,
    get_effective_channel_policy,
)
from singulr.services.copy_match import Pattern, find_copy, pattern_from_profile
from singulr.services.join_velocity import join_burst_risk_factor, peek_join_velocity
from singulr.services.keystroke import MIN_RHYTHM_POSITIONS, comparable_rhythm_similarity
from singulr.services.keystroke_validation import keystroke_risk_factors_from_profile
from singulr.services.network_reputation import (
    compute_network_score,
    network_decision_from_score,
)
from singulr.services.pattern_store import recent_patterns
from singulr.services.reinstatement import is_ban_blocking
from singulr.services.reverification import MEMBER_STATUSES
from singulr.services.rhythm_match import MIN_POOL_MEMBERS, rhythm_links_ban
from singulr.services.social_profile import (
    ROLE_WORD_SCORE,
    SocialProfileContext,
    SocialProfileProviderError,
    SocialProfileResult,
    analyze_social_profile,
)

ENV_ANOMALY_RISK = 20
# Chain outage is fail-open by owner decision (2026-07-05): the user proceeds
# through local checks, but the factor must surface in admin output.
CHAIN_UNAVAILABLE_FACTOR = "chain_unavailable"

# How long an IP match with a ban of this community counts.
IP_BAN_SCORE_MAX_AGE_DAYS = 30
RECENT_IP_BAN_MAX_AGE_DAYS = 7
# Members needed, and compared at most, before typing rhythm can rank a ban first.
# Below the minimum, and for samples with hold times, `rhythm_links_ban` decides instead.
RHYTHM_MIN_MEMBERS = 20
RHYTHM_MAX_MEMBERS = 40
# Newest rows read to fill the pool: some cannot be compared, or repeat a person.
RHYTHM_CANDIDATE_ROWS = 4 * RHYTHM_MAX_MEMBERS


async def _prior_rejections(
    session: AsyncSession,
    *,
    fingerprint_hash: str,
    channel_id: int,
) -> tuple[int, int]:
    """Recent caught attempts (block/pending) for this device in OTHER channels.

    Returns (attempt count, distinct channel count). Only shared attempts
    count — an opted-out channel's rejections stay private to it.
    """
    settings = get_settings()
    cutoff = datetime.now(UTC) - timedelta(days=settings.attempt_intel_window_days)
    row = (
        await session.execute(
            select(func.count(), func.count(func.distinct(IPSession.channel_id))).where(
                IPSession.fingerprint_hash == fingerprint_hash,
                IPSession.action.in_(["block", "pending"]),
                IPSession.channel_id != channel_id,
                IPSession.shared.is_(True),
                IPSession.timestamp >= cutoff,
            )
        )
    ).one()
    return row[0], row[1]


def _in_community(column, channel_id: int | None) -> list:
    """Filters for rows of this chat; callers without channel context see every chat."""
    return [] if channel_id is None else [of_this_chat(column, channel_id)]


async def _ban_history(chain: ChainClient, fingerprint_hash: str) -> list[dict]:
    """On-chain ban records, or none when they cannot be read (best-effort)."""
    try:
        return await chain.get_ban_history(fingerprint_hash)
    except Exception:  # noqa: BLE001 — enrichment must never break the gate
        return []


def _network_origin_factors(history: list[dict]) -> list[str]:
    """Origin-story factors from on-chain ban history (capped)."""
    return [
        f"network_ban:{entry['category']}:{entry['severity']}"
        for entry in history
        if entry.get("status") == "active"
    ][:3]


def _registry_history_factor(history: list[dict], own: set[int]) -> str | None:
    """Other communities' bans and lifts in the registry, as one factor; None without any.

    ``registry_history:<bans>:<communities>:<lifted>:<lifted communities>:<category>=<n>,...``
    then ``:latest`` when the history read was full, so older entries may be missing.
    """
    entries = [entry for entry in history if entry["channel_id"] not in own]
    if not entries:
        return None
    lifted = [entry for entry in entries if entry["status"] == "overturned"]
    categories = Counter(entry["category"] for entry in entries)
    counted = ",".join(
        f"{name}={count}"
        for name, count in sorted(categories.items(), key=lambda item: (-item[1], item[0]))
    )
    communities = len({entry["channel_id"] for entry in entries})
    lifted_communities = len({entry["channel_id"] for entry in lifted})
    latest = ":latest" if len(history) >= BAN_HISTORY_LIMIT else ""
    return (
        f"registry_history:{len(entries)}:{communities}:{len(lifted)}:"
        f"{lifted_communities}:{counted}{latest}"
    )


async def _own_registry_ids(session: AsyncSession, channel_id: int | None) -> set[int]:
    """The registry ids this chat wrote under: the present one and any before an upgrade."""
    if channel_id is None:
        return set()
    earlier = await session.scalars(
        select(ChatFormerId.former_id).where(ChatFormerId.channel_id == channel_id)
    )
    return {channel_id_to_chain(value) for value in (channel_id, *earlier)}


def _worst_ban_per_community(bans: list[Ban], policy: EffectivePolicy) -> list[dict]:
    """Category and severity of each community's most severe blocking ban.

    A community counts once, however many of its accounts share the fingerprint.
    """
    ranks = [severity.value for severity in BanSeverity]

    def weight(meta: dict) -> tuple[int, int]:
        rank = ranks.index(meta["severity"]) if meta["severity"] in ranks else -1
        return rank, compute_network_score([meta], policy=policy)

    worst: dict[int | None, dict] = {}
    for ban in bans:
        if not is_ban_blocking(ban):
            continue
        meta = {"category": ban.category, "severity": ban.severity}
        kept = worst.get(ban.channel_id)
        if kept is None or weight(meta) > weight(kept):
            worst[ban.channel_id] = meta
    return list(worst.values())


def _ban_visibility(channel_id: int | None) -> list:
    """Filters restricting bans to those visible to the joining channel.

    Shared bans apply deployment-wide; unshared (opted-out) bans only to their
    own community (see ``_own_ban``). Callers without channel context keep the
    global behavior.
    """
    if channel_id is None:
        return []
    return [or_(Ban.shared.is_(True), *_own_ban(channel_id))]


def _is_own(ban: Ban, channel_id: int | None) -> bool:
    """``_own_ban`` for a row already read."""
    if channel_id is None or ban.channel_id is None:
        return True
    return ban.channel_id in (channel_id, 0, *get_settings().trusted_channel_id_list)


def _own_ban(channel_id: int | None) -> list:
    """Filters for bans of this community: its own, a trusted channel's or the operator's.

    A ban without a channel (NULL or 0) was made by the operator. Callers without
    channel context treat every ban as their own.
    """
    if channel_id is None:
        return []
    trusted = get_settings().trusted_channel_id_list
    return [
        or_(
            Ban.channel_id == channel_id,
            Ban.channel_id.is_(None),
            Ban.channel_id.in_([0, *trusted]),
        )
    ]


async def _member_shares_ban_fingerprint(
    session: AsyncSession,
    *,
    bans: list[Ban],
    fingerprint_hash: str,
    telegram_user_id: int,
    channel_id: int | None,
) -> bool:
    """R3b and R4b: an admitted member here, not a banned account, has this fingerprint."""
    filters = [
        *_in_community(Profile.channel_id, channel_id),
        Profile.status.in_(MEMBER_STATUSES),
        Profile.fingerprint_hash == fingerprint_hash,
        Profile.telegram_user_id != telegram_user_id,
    ]
    banned_ids = [b.telegram_user_id for b in bans if b.telegram_user_id is not None]
    if banned_ids:
        filters.append(Profile.telegram_user_id.not_in(banned_ids))
    return await session.scalar(select(Profile.id).where(*filters).limit(1)) is not None


async def _joiner_is_member_on(
    session: AsyncSession,
    *,
    fingerprint_hash: str,
    telegram_user_id: int,
    channel_id: int | None,
) -> bool:
    """R3b and R4b: the joiner's own admitted record here has this fingerprint.

    R1 has passed, so the joiner is not a banned account of this community.
    """
    found = await session.scalar(
        select(Profile.id)
        .where(
            *_in_community(Profile.channel_id, channel_id),
            Profile.status.in_(MEMBER_STATUSES),
            Profile.fingerprint_hash == fingerprint_hash,
            Profile.telegram_user_id == telegram_user_id,
        )
        .limit(1)
    )
    return found is not None


async def _token_bans(
    session: AsyncSession,
    device_token_hash: str,
    *,
    channel_id: int | None,
    active: list,
) -> tuple[Ban | None, list[Ban]]:
    """R2: the ban of this community this browser is on, and other communities' that remember it.

    One statement for both places a token is kept: the ban itself, and the further browsers
    the banned account came back in. The second list is empty when a ban holds the token.
    """
    remembering = select(BanDeviceToken.ban_id).where(
        BanDeviceToken.device_token_hash == device_token_hash
    )
    holding = select(Ban.id).where(Ban.device_token_hash == device_token_hash)
    rows = (
        await session.execute(
            # A union, not OR: each side follows its own index.
            select(Ban, Ban.id.in_(remembering))
            .where(Ban.id.in_(holding.union_all(remembering)), *active)
            .order_by(Ban.id)
        )
    ).all()
    for ban, _ in rows:
        if ban.device_token_hash == device_token_hash and _is_own(ban, channel_id):
            return ban, []
    remembered = [ban for ban, is_remembered in rows if is_remembered]
    own = next((ban for ban in remembered if _is_own(ban, channel_id)), None)
    return own, [ban for ban in remembered if not _is_own(ban, channel_id)]


async def active_account_ban(
    session: AsyncSession, telegram_user_id: int, channel_id: int | None
) -> Ban | None:
    """R1: the active ban of this community on this account, if there is one."""
    return await session.scalar(
        select(Ban).where(
            Ban.telegram_user_id == telegram_user_id,
            Ban.status == "active",
            *_ban_visibility(channel_id),
            *_own_ban(channel_id),
        )
    )


async def is_own_ban(session: AsyncSession, ban_id: int, channel_id: int) -> bool:
    """True when the ban record belongs to this community."""
    found = await session.scalar(select(Ban.id).where(Ban.id == ban_id, *_own_ban(channel_id)))
    return found is not None


async def _on_devices_of(session: AsyncSession, lifted: list[Ban]) -> tuple[list, list]:
    """Conditions for the bans that R2, then R3, would match on a device of these records."""
    tokens = {ban.device_token_hash for ban in lifted if ban.device_token_hash}
    tokens.update(
        await session.scalars(
            select(BanDeviceToken.device_token_hash).where(
                BanDeviceToken.ban_id.in_([ban.id for ban in lifted])
            )
        )
    )
    remembering = select(BanDeviceToken.ban_id).where(BanDeviceToken.device_token_hash.in_(tokens))
    devices = [
        and_(Ban.fingerprint_hash == ban.fingerprint_hash, Ban.ip_hash == ban.ip_hash)
        for ban in lifted
        if ban.ip_hash
    ]
    return [Ban.device_token_hash.in_(tokens), Ban.id.in_(remembering)], devices


async def record_clearance(
    session: AsyncSession, *, telegram_user_id: int, channel_id: int, lifted: list[Ban]
) -> None:
    """After an approved appeal: remember which other accounts' bans it was about.

    Those are the ones this chat made that R2 or R3 match on a device of a record just lifted:
    its admins have no say over the operator's ban or a trusted chat's. The caller commits.
    """
    browsers, devices = await _on_devices_of(session, lifted)
    covered = await session.scalars(
        select(Ban.id).where(
            or_(*browsers, *devices),
            or_(Ban.telegram_user_id.is_(None), Ban.telegram_user_id != telegram_user_id),
            Ban.status == "active",
            Ban.channel_id == channel_id,
        )
    )
    session.add_all(
        AppealClearance(telegram_user_id=telegram_user_id, channel_id=channel_id, ban_id=ban_id)
        for ban_id in covered
    )


async def ban_beyond_this_chat(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    channel_id: int,
    lifted: list[Ban],
    fallback: set[str],
) -> Ban | None:
    """The operator's or a trusted chat's ban that still refuses the account after an Unban.

    This chat cannot lift or clear it. The operator's comes first: it outlasts the others.
    ``fallback`` holds the hashes of the fallback ids, which never deny on their own.
    """
    trusted = [c for c in get_settings().trusted_channel_id_list if c != channel_id]
    browsers, devices = await _on_devices_of(session, lifted)
    beyond = (
        or_(Ban.channel_id.is_(None), Ban.channel_id.in_([0, *trusted])),
        Ban.status == "active",
    )
    certain = or_(Ban.telegram_user_id == telegram_user_id, *browsers)
    bans = list(await session.scalars(select(Ban).where(certain, *beyond)))
    if devices:
        for ban in await session.scalars(select(Ban).where(or_(*devices), *beyond)):
            if ban.fingerprint_hash not in fallback and await _address_still_denies(
                session,
                fingerprint_hash=ban.fingerprint_hash,
                telegram_user_id=telegram_user_id,
                channel_id=channel_id,
            ):
                bans.append(ban)
    return min(bans, key=lambda ban: (bool(ban.channel_id), ban.id), default=None)


async def _address_still_denies(
    session: AsyncSession, *, fingerprint_hash: str, telegram_user_id: int, channel_id: int
) -> bool:
    """A banned fingerprint and address: R3 or strict R3b deny, any other R3b only holds."""
    policy = await _resolve_effective_policy(session, channel_id=channel_id, policy=None)
    if _preset(policy) == "strict":
        return True
    bans = await session.scalars(
        select(Ban).where(
            Ban.fingerprint_hash == fingerprint_hash,
            Ban.status == "active",
            *_own_ban(channel_id),
        )
    )
    who = {
        "fingerprint_hash": fingerprint_hash,
        "telegram_user_id": telegram_user_id,
        "channel_id": channel_id,
    }
    return not (
        await _member_shares_ban_fingerprint(session, bans=list(bans), **who)
        or await _joiner_is_member_on(session, **who)
    )


async def _cleared_matches(
    session: AsyncSession,
    *,
    telegram_user_id: int,
    channel_id: int,
    fingerprint_hash: str,
    addresses: list[str],
    device_token_hash: str | None,
) -> list[int]:
    """The cleared bans that R2 or R3 would match on this attempt."""
    # Nearly every account has none: the bans and their browsers are then not read again.
    cleared = (
        AppealClearance.telegram_user_id == telegram_user_id,
        AppealClearance.channel_id == channel_id,
    )
    if await session.scalar(select(AppealClearance.id).where(*cleared).limit(1)) is None:
        return []
    matches = [and_(Ban.fingerprint_hash == fingerprint_hash, Ban.ip_hash.in_(addresses))]
    if device_token_hash:
        remembering = select(BanDeviceToken.ban_id).where(
            BanDeviceToken.device_token_hash == device_token_hash
        )
        matches += [Ban.device_token_hash == device_token_hash, Ban.id.in_(remembering)]
    found = await session.scalars(
        select(Ban.id)
        .join(AppealClearance, AppealClearance.ban_id == Ban.id)
        .where(
            *cleared,
            # Banned again since the admins decided: a new ban, which they have not seen.
            Ban.banned_at <= AppealClearance.created_at,
            Ban.status == "active",
            or_(*matches),
        )
        .order_by(Ban.id)
    )
    return list(found)


async def _only_cleared_chain_entries(
    session: AsyncSession, chain: ChainClient, fingerprint_hash: str, cleared: list[int]
) -> bool:
    """True when every active registry entry for this fingerprint is of a cleared ban."""
    written = {
        channel_id_to_chain(channel)
        for channel in await session.scalars(
            # The id each record was written under: an upgrade changes `channel_id`.
            select(func.coalesce(Ban.chain_channel_id, Ban.channel_id)).where(
                Ban.id.in_(cleared),
                Ban.fingerprint_hash == fingerprint_hash,
                Ban.chain_tx.is_not(None),
            )
        )
    }
    if not written:
        return False
    # The history is empty when it cannot be read, and holds only the last entries: the
    # count shows whether all the active ones are there.
    active_bans = (await chain.get_reputation(fingerprint_hash))["active_bans"]
    active = [
        entry
        for entry in await chain.get_ban_history(fingerprint_hash)
        if entry["status"] == "active"
    ]
    return len(active) == active_bans and all(entry["channel_id"] in written for entry in active)


class Decision(str, Enum):
    """Verification outcome.

    APPROVE admits, FLAG admits with a note to the admins, PENDING holds the
    join request and BLOCK denies it. BLOCK only follows a match with an earlier ban.
    """

    APPROVE = "approve"
    FLAG = "flag"
    PENDING = "pending"
    BLOCK = "block"


_SEVERITY = {Decision.APPROVE: 0, Decision.FLAG: 1, Decision.PENDING: 2, Decision.BLOCK: 3}


@dataclass
class MatchResult:
    """Result of registry and similarity checks."""

    decision: Decision
    reason: str
    risk_factors: list[str] = field(default_factory=list)
    matched_ban_id: int | None = None
    keystroke_score: float | None = None
    stylometry_score: float | None = None


def _env_anomaly_detected(env_flags: dict | None) -> bool:
    """True when browser reports automation or headless signals."""
    if not env_flags:
        return False
    return bool(env_flags.get("webdriver") or env_flags.get("headless_ua"))


def _preset(policy: EffectivePolicy) -> str:
    """Column of the rule table; an unknown preset behaves as balanced."""
    if policy.security_preset in ("open", "strict"):
        return policy.security_preset
    return "balanced"


def _banned_within(ban: Ban, days: int) -> bool:
    """True when the ban was created at most ``days`` ago."""
    banned_at = ban.banned_at
    if banned_at.tzinfo is None:
        banned_at = banned_at.replace(tzinfo=UTC)
    return banned_at >= datetime.now(UTC) - timedelta(days=days)


async def _resolve_effective_policy(
    session: AsyncSession,
    *,
    channel_id: int | None,
    policy: EffectivePolicy | None,
) -> EffectivePolicy:
    """Load channel policy or build defaults from settings."""
    if policy is not None:
        return policy
    if channel_id is not None:
        return await get_effective_channel_policy(session, channel_id)
    settings = get_settings()
    return EffectivePolicy(
        channel_id=channel_id or 0,
        security_preset=settings.default_security_preset,
        ban_evasion_auto_deny_threshold=settings.ban_evasion_auto_deny_threshold,
        local_similarity_flag_threshold=settings.local_similarity_flag_threshold,
        network_registry_mode=settings.default_network_registry_mode,
        share_bans_to_network=False,
        network_auto_reject_categories=list(DEFAULT_NETWORK_AUTO_REJECT),
        instant_ban_categories=list(DEFAULT_INSTANT_BAN_CATEGORIES),
        social_profiling_enabled=settings.default_social_profiling_enabled,
        social_api_fail_mode=settings.default_social_api_fail_mode,
        social_pending_score_threshold=settings.default_social_pending_score_threshold,
        social_external_api_enabled=False,
        admin_ops_chat_id=settings.log_channel_id or None,
        automation_flag_mode=settings.default_automation_flag_mode,
        ai_pending_score_threshold=settings.default_ai_pending_score_threshold,
    )


def _newest_profiles(
    columns: list,
    *,
    parts: list[tuple],
    channel_id: int | None,
    limit: int,
) -> Select:
    """``columns`` of the newest ``limit`` profiles of this chat among all ``parts``.

    A part is (filters, index columns they hold fixed, time column); rows are ordered by
    that time, then id. Each part and stored chat value is one ordered, limited read, and
    the reads are merged: one read with OR over them cannot follow an index and sorts
    every matching row. The parts must not overlap.
    """
    # A leading column that is one value within a read changes no order there; Postgres
    # needs it in the order to read NULL values in index order.
    chats = (
        [([], [])]
        if channel_id is None
        else [
            ([value], [Profile.channel_id])
            for value in chat_values(Profile.channel_id, channel_id)
        ]
    )
    reads = [
        select(*columns, written.label("written_at"), Profile.id.label("row_id"))
        .where(*chat, *filters)
        .order_by(*(column.desc() for column in (*chat_column, *fixed, written, Profile.id)))
        .limit(limit)
        .subquery()
        for filters, fixed, written in parts
        for chat, chat_column in chats
    ]
    merged = reads[0] if len(reads) == 1 else union_all(*map(select, reads)).subquery()
    return (
        select(*(merged.c[column.key] for column in columns))
        .order_by(merged.c.written_at.desc(), merged.c.row_id.desc())
        .limit(limit)
    )


async def _rhythm_member_pool(
    session: AsyncSession,
    *,
    device_type: str | None,
    capture_method: str,
    excluded: set[int],
    channel_id: int | None,
) -> list[Row]:
    """The newest comparable member records of this chat, one per person.

    The JSON checks run here, on a bounded set of rows: in SQL they read every
    member profile.
    """
    # One part per status: the index is in creation order only within one.
    candidates = await session.execute(
        _newest_profiles(
            [Profile.id, Profile.telegram_user_id, Profile.keystroke_profile],
            parts=[
                (
                    [
                        Profile.status == status,
                        Profile.device_type == device_type,
                        Profile.telegram_user_id.not_in(excluded),
                    ],
                    [],
                    Profile.created_at,
                )
                for status in MEMBER_STATUSES
            ],
            channel_id=channel_id,
            limit=RHYTHM_CANDIDATE_ROWS,
        )
    )
    comparable = []
    for row in candidates:
        stored = row.keystroke_profile or {}
        method = stored.get("capture_method")
        if ("key_events" if method is None else method) != capture_method:
            continue
        if (stored.get("keystroke_count") or 0) >= MIN_RHYTHM_POSITIONS:
            comparable.append(row)
    # A person can hold several rows: only their newest comparable one is in the pool.
    newest: dict[int, int] = {}
    for row in comparable:
        newest[row.telegram_user_id] = max(row.id, newest.get(row.telegram_user_id, 0))
    return [row for row in comparable if newest[row.telegram_user_id] == row.id][
        :RHYTHM_MAX_MEMBERS
    ]


def _has_holds(profile: dict) -> bool:
    """True when the sample carries enough key hold times to be compared by them."""
    return sum(hold > 0 for hold in profile.get("holds") or []) >= MIN_RHYTHM_POSITIONS


async def _rhythm_ranks_ban_first(
    session: AsyncSession,
    *,
    ban: Ban,
    keystroke_profile: dict,
    telegram_user_id: int,
    channel_id: int | None = None,
) -> bool:
    """True when the joiner's typing links them to the banned identity.

    With hold times on both sides, or 5 to 19 comparable members, the joiner must be close to
    the ban's newest sample for this pool (`rhythm_links_ban`). Otherwise, from 20 members on,
    the ban must rank first among them.

    Only call this for a ban already linked to the joiner by IP or fingerprint.
    """
    # A sample left in another community says nothing here. A trusted chat's ban also reads
    # the chat it was made in. An operator's ban (no chat) covers every community, so its
    # samples are read from all of them.
    if channel_id is None or not ban.channel_id:
        community = []
    else:
        own_chat = of_this_chat(Profile.channel_id, channel_id)
        community = [
            own_chat
            if ban.channel_id == channel_id
            else or_(own_chat, of_this_chat(Profile.channel_id, ban.channel_id))
        ]
    if ban.telegram_user_id is None:
        filters = [
            and_(Profile.fingerprint_hash == ban.fingerprint_hash, Profile.status == "banned")
        ]
    else:
        identity_ids = (
            await session.scalars(
                select(Profile.identity_id).where(
                    Profile.telegram_user_id == ban.telegram_user_id,
                    Profile.identity_id.is_not(None),
                    *community,
                )
            )
        ).all()
        filters = [Profile.telegram_user_id == ban.telegram_user_id]
        if identity_ids:
            filters.append(Profile.identity_id.in_(identity_ids))
    banned = (
        await session.scalars(
            select(Profile)
            .where(or_(*filters), *community)
            .order_by(Profile.created_at.desc(), Profile.id.desc())
        )
    ).all()
    # Newest first, so the first entry is the ban's newest comparable sample.
    comparable = [
        (score, profile)
        for profile in banned
        if (
            score := comparable_rhythm_similarity(
                keystroke_profile, profile.keystroke_profile or {}
            )
        )
        is not None
    ]
    if not comparable:
        return False
    # The banned account's own samples; a linked account's only when it left none.
    ban_scores = [
        pair for pair in comparable if pair[1].telegram_user_id == ban.telegram_user_id
    ] or comparable
    best_ban_score = max(score for score, _ in ban_scores)
    newest_ban_sample = ban_scores[0][1].keystroke_profile

    excluded = {profile.telegram_user_id for profile in banned} | {telegram_user_id}
    if ban.telegram_user_id is not None:
        excluded.add(ban.telegram_user_id)
    members = await _rhythm_member_pool(
        session,
        device_type=keystroke_profile.get("device_type"),
        capture_method=keystroke_profile.get("capture_method", "key_events"),
        excluded=excluded,
        channel_id=channel_id,
    )
    member_scores = [
        score
        for member in members
        if (
            score := comparable_rhythm_similarity(
                keystroke_profile, member.keystroke_profile or {}
            )
        )
        is not None
    ]
    if len(member_scores) < MIN_POOL_MEMBERS:
        return False
    both_have_holds = _has_holds(keystroke_profile) and _has_holds(newest_ban_sample)
    if both_have_holds or len(member_scores) < RHYTHM_MIN_MEMBERS:
        return rhythm_links_ban(
            keystroke_profile,
            [newest_ban_sample],
            [member.keystroke_profile or {} for member in members],
        )
    return max(member_scores) < best_ban_score


async def _sample_was_copied(
    session: AsyncSession,
    *,
    pattern: Pattern,
    telegram_user_id: int,
    channel_id: int | None,
) -> bool:
    """R9d: this sample is a near-copy of one another account sent here lately."""
    others = await recent_patterns(
        session, telegram_user_id=telegram_user_id, channel_id=channel_id
    )
    return find_copy(pattern, others) is not None


async def check_ip_velocity(
    session: AsyncSession, ip_hash: str, channel_id: int | None = None
) -> bool:
    """True when the same IP hash verified 2+ distinct users of this chat within 24 hours."""
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    distinct_users = await session.scalar(
        select(func.count(func.distinct(IPSession.telegram_user_id))).where(
            IPSession.ip_hash == ip_hash,
            IPSession.timestamp >= cutoff,
            *_in_community(IPSession.channel_id, channel_id),
        )
    )
    return (distinct_users or 0) >= 2


def _token_social_context(
    token_row: VerificationToken, telegram_user_id: int, channel_id: int
) -> SocialProfileContext:
    """The profile the name check reads for a verification link."""
    return SocialProfileContext(
        telegram_user_id=telegram_user_id,
        channel_id=channel_id,
        username=token_row.join_username,
        display_name=token_row.join_display_name,
        language_code=token_row.join_language_code,
        channel_title=token_row.join_channel_title,
        verify_token=token_row.token,
    )


async def ask_social_profile(
    session: AsyncSession, token_row: VerificationToken, policy: EffectivePolicy
) -> SocialProfileResult | SocialProfileProviderError:
    """The name check's answer for a link, to hand to ``check_known_bad`` later.

    A failure is returned, not raised, so the check decides on it without asking again.
    """
    try:
        return await analyze_social_profile(
            session,
            _token_social_context(token_row, token_row.telegram_user_id, token_row.channel_id),
            policy=policy,
            token_row=token_row,
        )
    except SocialProfileProviderError as exc:
        return exc


async def check_known_bad(
    session: AsyncSession,
    chain: ChainClient,
    *,
    telegram_user_id: int,
    fingerprint_hash: str,
    fingerprint_confidence: float | None = None,
    ip_hash: str | None,
    keystroke_profile: dict | None = None,
    typing_pattern: Pattern | None = None,
    stylometry_vector: dict | None = None,
    env_flags: dict | None = None,
    channel_id: int | None = None,
    policy: EffectivePolicy | None = None,
    token_row: VerificationToken | None = None,
    social_context: SocialProfileContext | None = None,
    device_token_hash: str | None = None,
    fingerprint_weak: bool = False,
    legacy_ip_hash: str | None = None,
    too_fast_by_server_clock: bool = False,
    device_profile_hash: str | None = None,
    social_answer: SocialProfileResult | SocialProfileProviderError | None = None,
) -> MatchResult:
    """Apply the rule table in tests/e2e/EXPECTATIONS.md; the strongest outcome wins.

    ``fingerprint_weak`` marks the fallback id that many people share: it cannot deny
    on its own, and a ban of it counts as shared with members.
    ``fingerprint_confidence`` comes from the client and changes no decision.
    Writing style alone decides nothing, so ``stylometry_vector`` is not used.
    """
    effective_policy = await _resolve_effective_policy(
        session, channel_id=channel_id, policy=policy
    )
    preset = _preset(effective_policy)
    # The column for evidence from outside this community (R10).
    foreign_decision = Decision.FLAG if preset == "open" else Decision.PENDING
    factors: list[str] = []
    outcomes: list[tuple[Decision, str, int | None]] = []
    only_lifted_history = False
    attempt_count = 0
    ip_ban: Ban | None = None
    ip_velocity = False
    # A ban recorded before IPv6 networks holds the hash of the whole address.
    addresses = [value for value in (ip_hash, legacy_ip_hash) if value]

    if channel_id is not None:
        burst_factor = join_burst_risk_factor(peek_join_velocity(channel_id))
        if burst_factor:
            factors.append(burst_factor)

    visibility = _ban_visibility(channel_id)
    own = _own_ban(channel_id)
    active = [Ban.status == "active", *visibility]

    # R1
    ban_by_user = await active_account_ban(session, telegram_user_id, channel_id)
    if ban_by_user:
        return MatchResult(
            Decision.BLOCK,
            EXISTING_BAN_REASON,
            ["exact_user_id_match"],
            matched_ban_id=ban_by_user.id,
        )

    # An approved appeal: an R2 or R3 match with a ban it was about is a note, and that ban
    # is left out of the rules below.
    cleared: list[int] = []
    if channel_id is not None:
        cleared = await _cleared_matches(
            session,
            telegram_user_id=telegram_user_id,
            channel_id=channel_id,
            fingerprint_hash=fingerprint_hash,
            addresses=addresses,
            device_token_hash=device_token_hash,
        )
    if cleared:
        active.append(Ban.id.not_in(cleared))
        factors.append("cleared_on_appeal")
        outcomes.append(
            (Decision.FLAG, "Matches a ban that an approved appeal was about", cleared[0])
        )

    # R2
    # Another community's bans that remember this browser; read with R2, used by R10.
    foreign_remembered: list[Ban] = []
    if device_token_hash:
        ban_by_token, foreign_remembered = await _token_bans(
            session, device_token_hash, channel_id=channel_id, active=active
        )
        if ban_by_token:
            return MatchResult(
                Decision.BLOCK,
                DEVICE_TOKEN_BAN_REASON,
                ["exact_device_token_match"],
                matched_ban_id=ban_by_token.id,
            )

    # R3
    # Several own rows can hold it (this chat, a trusted one, the operator); the one
    # with the joiner's IP address is the one that counts.
    bans_by_fp = (
        await session.scalars(
            select(Ban)
            .where(Ban.fingerprint_hash == fingerprint_hash, *active, *own)
            .order_by(Ban.id)
        )
    ).all()
    ban_by_fp = next(
        (ban for ban in bans_by_fp if ban.ip_hash in addresses),
        bans_by_fp[0] if bans_by_fp else None,
    )
    same_ip = bool(ban_by_fp and ban_by_fp.ip_hash in addresses)
    # Whether an admitted member uses the banned fingerprint; None until it has been read.
    member_on_ban_fp: bool | None = None
    if same_ip and not fingerprint_weak:
        # R3b: below strict, a member on that fingerprint turns the denial into a hold.
        if preset != "strict":
            member_on_ban_fp = await _member_shares_ban_fingerprint(
                session,
                bans=bans_by_fp,
                fingerprint_hash=fingerprint_hash,
                telegram_user_id=telegram_user_id,
                channel_id=channel_id,
            )
        if not member_on_ban_fp and not (
            preset != "strict"
            and await _joiner_is_member_on(
                session,
                fingerprint_hash=fingerprint_hash,
                telegram_user_id=telegram_user_id,
                channel_id=channel_id,
            )
        ):
            return MatchResult(
                Decision.BLOCK,
                DEVICE_ADDRESS_BAN_REASON,
                ["exact_fingerprint_match", "ip_hash_match"],
                matched_ban_id=ban_by_fp.id,
            )

    # R4a / R4b
    shared_with_member = False
    # Whether a member here uses this fingerprint; None until something has read it.
    fp_member: bool | None = None
    if ban_by_fp:
        factors.append("exact_fingerprint_match")
        if same_ip:
            if fingerprint_weak:
                reason = "Fallback fingerprint and IP address match a ban"
            else:
                factors.append("shared_fingerprint_with_member")
                reason = (
                    "Fingerprint and IP address match a ban; "
                    "members here have the same device fingerprint"
                )
            outcomes.append((Decision.PENDING, reason, ban_by_fp.id))
        if member_on_ban_fp is None:
            member_on_ban_fp = await _member_shares_ban_fingerprint(
                session,
                bans=bans_by_fp,
                fingerprint_hash=fingerprint_hash,
                telegram_user_id=telegram_user_id,
                channel_id=channel_id,
            )
        shared_with_member = (
            fingerprint_weak
            or member_on_ban_fp
            or await _joiner_is_member_on(
                session,
                fingerprint_hash=fingerprint_hash,
                telegram_user_id=telegram_user_id,
                channel_id=channel_id,
            )
        )
        # Only a find settles it: this read leaves out the banned accounts.
        if member_on_ban_fp:
            fp_member = True
        if not shared_with_member:
            decision = Decision.FLAG if preset == "open" else Decision.PENDING
        elif preset == "strict":
            decision = Decision.PENDING
        else:
            decision = Decision.FLAG if preset == "balanced" else Decision.APPROVE
        outcomes.append((decision, "Device fingerprint matches a ban", ban_by_fp.id))

    # R6 / R7
    member_with_fp = (
        select(Profile.id)
        .where(
            Profile.status.in_(MEMBER_STATUSES),
            Profile.telegram_user_id != telegram_user_id,
            Profile.fingerprint_hash == fingerprint_hash,
            *_in_community(Profile.channel_id, channel_id),
        )
        .limit(1)
    )
    if device_token_hash:
        member_by_token = await session.scalar(
            select(Profile.id)
            .where(
                Profile.status.in_(MEMBER_STATUSES),
                Profile.telegram_user_id != telegram_user_id,
                Profile.device_token_hash == device_token_hash,
                *_in_community(Profile.channel_id, channel_id),
            )
            .limit(1)
        )
    else:
        member_by_token = None
    if member_by_token is not None:
        factors.append("multi_account_fingerprint")
        outcomes.append(
            (
                Decision.FLAG if preset == "open" else Decision.PENDING,
                "Device already linked to another approved account",
                None,
            )
        )
    elif not ban_by_fp:
        fp_member = await session.scalar(member_with_fp) is not None
        if fp_member:
            factors.append("shared_fingerprint_with_member")

    # R10
    if own:
        identifiers = [Ban.telegram_user_id == telegram_user_id]
        # Many people share the fallback id, so it matches no other community's ban.
        if not fingerprint_weak:
            identifiers.append(Ban.fingerprint_hash == fingerprint_hash)
        if device_token_hash:
            identifiers.append(Ban.device_token_hash == device_token_hash)
        foreign_ban = await session.scalar(
            select(Ban).where(or_(*identifiers), not_(own[0]), *active).limit(1)
        )
        if not foreign_ban and foreign_remembered:
            foreign_ban = foreign_remembered[0]
        if foreign_ban:
            factors.append(f"other_community_ban:{foreign_ban.category}")
            outcomes.append((foreign_decision, "Banned by another community", foreign_ban.id))

    chain_down = False
    chain_hit = False
    try:
        # Many people share the fallback id, so it is never looked up on chain.
        if not fingerprint_weak and await chain.is_banned(fingerprint_hash):
            chain_hit = True
            factors.append("chain_blacklist")
            history = await _ban_history(chain, fingerprint_hash)
            factors.extend(_network_origin_factors(history))
            if history:
                record = _registry_history_factor(
                    history, await _own_registry_ids(session, channel_id)
                )
                if record:
                    factors.append(record)
            # An own-community fingerprint ban is already decided by R4a/R4b.
            if not ban_by_fp and not (
                cleared
                and await _only_cleared_chain_entries(session, chain, fingerprint_hash, cleared)
            ):
                outcomes.append(
                    (foreign_decision, "Network history from other chats requires review", None)
                )
    except ChainUnavailableError:
        chain_down = True
        factors.append(CHAIN_UNAVAILABLE_FACTOR)

    if (
        not chain_down
        and not chain_hit
        and not fingerprint_weak
        and effective_policy.network_registry_mode != "off"
    ):
        history = None
        try:
            reputation = await chain.get_reputation(fingerprint_hash)
        except ChainUnavailableError:
            chain_down = True
            reputation = None
            factors.append(CHAIN_UNAVAILABLE_FACTOR)
        if reputation is not None and reputation["active_bans"] > 0:
            related_bans = (
                await session.scalars(
                    select(Ban)
                    .where(Ban.fingerprint_hash == fingerprint_hash, Ban.shared.is_(True))
                    .order_by(Ban.channel_id, Ban.id)
                )
            ).all()
            active_meta = _worst_ban_per_community(related_bans, effective_policy)
            network_score = reputation["score"]
            if active_meta:
                network_score = max(
                    network_score, compute_network_score(active_meta, policy=effective_policy)
                )
            factors.append(f"network_score:{network_score}")
            network_outcome = network_decision_from_score(
                network_score, policy=effective_policy
            )
            if network_outcome in {"block", "pending"}:
                history = await _ban_history(chain, fingerprint_hash)
                factors.extend(_network_origin_factors(history))
                if not ban_by_fp:
                    outcomes.append((foreign_decision, "Network reputation review", None))
        if not chain_down:
            if history is None:
                history = await _ban_history(chain, fingerprint_hash)
            if history:
                own_ids = await _own_registry_ids(session, channel_id)
                record = _registry_history_factor(history, own_ids)
                if record:
                    factors.append(record)
                    # The registry can change between two reads: never "all lifted" if one stands.
                    only_lifted_history = not any(
                        entry["status"] == "active" and entry["channel_id"] not in own_ids
                        for entry in history
                    )

    if channel_id is not None and not fingerprint_weak:
        attempt_count, attempt_channels = await _prior_rejections(
            session,
            fingerprint_hash=fingerprint_hash,
            channel_id=channel_id,
        )
        if attempt_count:
            factors.append(f"prior_blocks:{attempt_count}")
            # A phone that members here share is common: the attempts decide nothing.
            if fp_member is None:
                fp_member = await session.scalar(member_with_fp) is not None
            # Below the R10 threshold they add no score either: other communities
            # change an outcome here only through R10.
            if (
                fp_member
                or attempt_count < get_settings().attempt_escalation_threshold
                or attempt_channels < 2
            ):
                attempt_count = 0
            else:
                outcomes.append(
                    (
                        foreign_decision,
                        "Repeated ban-evasion attempts across protected chats",
                        None,
                    )
                )

    # R5
    recent_ip_ban: Ban | None = None
    if ip_hash:
        ip_ban = await session.scalar(
            select(Ban)
            .where(Ban.ip_hash.in_(addresses), *active, *own)
            .order_by(Ban.banned_at.desc())
            .limit(1)
        )
        if ip_ban:
            factors.append("ip_hash_match")
            if _banned_within(ip_ban, IP_BAN_SCORE_MAX_AGE_DAYS):
                recent_ip_ban = ip_ban
            if preset != "open" and _banned_within(ip_ban, RECENT_IP_BAN_MAX_AGE_DAYS):
                decision = Decision.PENDING if preset == "strict" else Decision.FLAG
                outcomes.append((decision, "IP address matches a recent ban", ip_ban.id))
        ip_velocity = await check_ip_velocity(session, ip_hash, channel_id)
        if ip_velocity:
            factors.append("ip_velocity")

    # R5b: the same machine as on a ban that holds this address. Every ban on the
    # address is looked at, not only the newest.
    machine_ban: Ban | None = None
    if recent_ip_ban and device_profile_hash:
        same_machine = await session.scalars(
            select(Ban)
            .where(
                Ban.ip_hash.in_(addresses),
                Ban.device_profile_hash == device_profile_hash,
                *active,
                *own,
            )
            .order_by(Ban.banned_at.desc())
            .limit(1)
        )
        machine_ban = next(
            (b for b in same_machine if _banned_within(b, IP_BAN_SCORE_MAX_AGE_DAYS)), None
        )
        if machine_ban:
            factors.append("device_profile_match")

    if _env_anomaly_detected(env_flags):
        factors.append(f"env_anomaly:+{ENV_ANOMALY_RISK}")

    if keystroke_profile:
        factors.extend(keystroke_risk_factors_from_profile(keystroke_profile))
    if too_fast_by_server_clock and "too_fast_verify" not in factors:
        factors.append("too_fast_verify")

    # R9
    automation_signals = compute_automation_signals(env_flags, factors)
    automation_score = sum(points for _, points in automation_signals)
    if automation_score > 0:
        factors.extend(
            f"automation_signal:{name}:+{points}" for name, points in automation_signals
        )
        factors.append(f"automation_score:{automation_score}")
    automation_outcome = resolve_automation_outcome(
        automation_signals,
        policy=effective_policy,
    )
    if automation_outcome is not None:
        # No earlier ban, so it holds, also under strict and the block mode.
        outcomes.append((Decision.PENDING, automation_outcome.reason, None))

    # R9d: a replayed sample holds at every preset and never denies.
    if keystroke_profile and await _sample_was_copied(
        session,
        # The submitted events give every gap; a stored profile only the thinned ones.
        pattern=typing_pattern or pattern_from_profile(keystroke_profile),
        telegram_user_id=telegram_user_id,
        channel_id=channel_id,
    ):
        factors.append("copied_typing_sample")
        outcomes.append((Decision.PENDING, "Typing sample copied from another account", None))

    # Typing rhythm is supporting evidence only, for bans already linked by IP or
    # fingerprint. An R4a ban already holds, so there it is recorded and not scored.
    rhythm_ban: Ban | None = None
    rhythm_recorded = False
    if keystroke_profile:
        for ban in (recent_ip_ban, ban_by_fp):
            if ban is None or not await _rhythm_ranks_ban_first(
                session,
                ban=ban,
                keystroke_profile=keystroke_profile,
                telegram_user_id=telegram_user_id,
                channel_id=channel_id,
            ):
                continue
            rhythm_recorded = True
            if ban is not ban_by_fp or shared_with_member:
                rhythm_ban = ban
    if rhythm_recorded:
        factors.append("rhythm_ranks_linked_ban")

    evasion_signals = compute_evasion_signals(
        ip_ban_match=recent_ip_ban is not None,
        device_profile_ban_match=machine_ban is not None,
        shared_fingerprint_ban_match=shared_with_member and preset != "open",
        rhythm_ranks_linked_ban=rhythm_ban is not None,
        ip_velocity=ip_velocity,
        prior_blocks=attempt_count,
        no_username=bool(token_row and not token_row.join_username),
        no_profile_photo=bool(
            token_row and token_row.join_has_profile_photo is False
        ),
    )
    evasion_score = sum(points for _, points in evasion_signals)
    settings = get_settings()
    if evasion_score >= settings.evasion_flag_threshold:
        factors.extend(
            f"evasion_signal:{name}:+{points}"
            for name, points in evasion_signals
        )
        factors.append(f"evasion_score:{evasion_score}")
        matched_ban = rhythm_ban or machine_ban or recent_ip_ban or ban_by_fp
        matched_ban_id = matched_ban.id if matched_ban else None
        if evasion_score >= settings.evasion_pending_threshold and preset != "open":
            outcomes.append(
                (Decision.PENDING, "Combined ban-evasion evidence requires review", matched_ban_id)
            )
        else:
            outcomes.append((Decision.FLAG, "Elevated risk — review recommended", matched_ban_id))

    if token_row:
        ctx = _token_social_context(
            token_row, telegram_user_id, channel_id or effective_policy.channel_id
        )
    else:
        ctx = social_context or SocialProfileContext(
            telegram_user_id=telegram_user_id,
            channel_id=channel_id or effective_policy.channel_id,
        )
    try:
        if isinstance(social_answer, SocialProfileProviderError):
            raise social_answer
        social = social_answer or await analyze_social_profile(
            session,
            ctx,
            policy=effective_policy,
            token_row=token_row,
        )
    except SocialProfileProviderError:
        social = None
        factors.append("social_provider_error")
        outcomes.append((Decision.PENDING, "Social profile check unavailable", None))

    if social is not None:
        if social.source_failed:
            factors.append("social_provider_error")
            if effective_policy.social_api_fail_mode == "fail_closed":
                outcomes.append((Decision.PENDING, "Social profile check unavailable", None))
        # R11
        hard = next(
            (c for c in social.hard_categories if c in effective_policy.instant_ban_categories),
            None,
        )
        if hard:
            factors.append(f"social_hard:{hard}")
            outcomes.append((Decision.PENDING, f"Social profile — {hard}", None))
        held = social.risk_score >= effective_policy.social_pending_score_threshold
        if held or social.risk_score >= ROLE_WORD_SCORE:
            for signal in social.soft_signals:
                factors.append(f"social_soft:{signal}")
            factors.append(f"social_score:{social.risk_score}")
            outcomes.append(
                (Decision.PENDING if held else Decision.FLAG, "Social profile review", None)
            )

    if only_lifted_history:
        # FLAG at every preset: the person is not held for lifted bans. Added last, so that
        # `max` gives any other reason of the same strength.
        outcomes.append((Decision.FLAG, "Earlier bans in other communities, all lifted", None))

    if outcomes:
        decision, reason, matched_ban_id = max(outcomes, key=lambda item: _SEVERITY[item[0]])
        if decision != Decision.APPROVE:
            return MatchResult(decision, reason, factors, matched_ban_id=matched_ban_id)

    # A lone chain-outage factor rides along on the approval so admin output
    # can note that the network check was skipped.
    return MatchResult(Decision.APPROVE, "Clean", factors)
