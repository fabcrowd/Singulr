"""One community never changes an outcome in another (tests/e2e/EXPECTATIONS.md, further rules)."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from singulr.config import get_settings
from singulr.models import Ban, IPSession, Profile
from singulr.services import matching
from singulr.services.chat_scope import of_this_chat
from singulr.services.keystroke import MIN_RHYTHM_POSITIONS
from singulr.services.reverification import MEMBER_STATUSES
from tests.test_engine_rules import (
    ADMIT,
    BANNED_USER,
    CHANNEL,
    DENY,
    FP,
    HOLD,
    IP,
    JOINER,
    MEMBER,
    NOTE,
    OTHER_CHANNEL,
    OTHER_IP,
    TOKEN,
    _add,
    _ban,
    _check,
    _flights,
    _member,
    _rhythm_world,
    _token_row,
    _typing,
)

TRUSTED = -100555


# --- 1: who shares a banned fingerprint (R4a / R4b) ------------------------------


async def test_r4a_ignores_a_member_of_another_chat(db_session: AsyncSession) -> None:
    await _add(db_session, _ban(), _member(fingerprint_hash=FP, channel_id=OTHER_CHANNEL))
    assert (await _check(db_session, fingerprint_hash=FP)).decision == HOLD


async def test_r4b_without_a_chat_counts_any_member(db_session: AsyncSession) -> None:
    await _add(db_session, _ban(), _member(fingerprint_hash=FP, channel_id=OTHER_CHANNEL))
    result = await _check(db_session, fingerprint_hash=FP, channel_id=None)
    assert result.decision == NOTE


async def test_shared_fingerprint_factor_is_this_chats(db_session: AsyncSession) -> None:
    await _add(db_session, _member(fingerprint_hash=FP, channel_id=OTHER_CHANNEL))
    result = await _check(db_session, fingerprint_hash=FP)
    assert "shared_fingerprint_with_member" not in result.risk_factors


async def test_a_primary_chat_record_without_a_chat_is_a_member(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "channel_id", CHANNEL)
    await _add(db_session, _ban(), _member(fingerprint_hash=FP, channel_id=None))
    assert (await _check(db_session, fingerprint_hash=FP)).decision == NOTE


# --- 2: a second account in one browser (R6) -------------------------------------


async def test_r6_ignores_an_account_admitted_in_another_chat(db_session: AsyncSession) -> None:
    await _add(db_session, _member(device_token_hash=TOKEN, channel_id=OTHER_CHANNEL))
    result = await _check(db_session, device_token_hash=TOKEN)
    assert result.decision == ADMIT
    assert "multi_account_fingerprint" not in result.risk_factors


# --- 3: a community always sees its own bans -------------------------------------


@pytest.mark.parametrize("origin", [None, 0, TRUSTED, CHANNEL])
@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        ({"telegram_user_id": BANNED_USER}, DENY),  # R1
        ({"device_token_hash": TOKEN}, DENY),  # R2
        ({"fingerprint_hash": FP, "ip_hash": IP}, DENY),  # R3
        ({"fingerprint_hash": FP}, HOLD),  # R4a
        ({"ip_hash": IP}, NOTE),  # R5
    ],
    ids=["r1", "r2", "r3", "r4a", "r5"],
)
async def test_an_unshared_own_ban_is_seen(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    origin: int | None,
    evidence: dict,
    expected: object,
) -> None:
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(TRUSTED))
    await _add(db_session, _ban(channel_id=origin, shared=False))
    result = await _check(db_session, **evidence)
    assert result.decision == expected
    assert not any(f.startswith("other_community_ban") for f in result.risk_factors)


async def test_an_unshared_ban_of_another_community_stays_invisible(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(TRUSTED))
    await _add(db_session, _ban(channel_id=OTHER_CHANNEL, shared=False))
    result = await _check(
        db_session,
        telegram_user_id=BANNED_USER,
        fingerprint_hash=FP,
        device_token_hash=TOKEN,
        ip_hash=IP,
    )
    assert result.decision == ADMIT
    assert result.risk_factors == []


@pytest.mark.parametrize("origin", [None, 0, TRUSTED])
async def test_the_join_request_of_an_account_banned_unshared_is_declined(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, origin: int | None
) -> None:
    monkeypatch.setattr(get_settings(), "trusted_channel_ids", str(TRUSTED))
    await _add(db_session, _ban(channel_id=origin, shared=False))
    assert await matching.active_account_ban(db_session, BANNED_USER, CHANNEL) is not None


# --- 4: attempts elsewhere and a phone that members share ------------------------


async def _attempts_elsewhere(session: AsyncSession) -> None:
    await _add(
        session,
        *[
            IPSession(
                ip_hash=OTHER_IP,
                telegram_user_id=10 + index,
                channel_id=chat,
                action="pending",
                fingerprint_hash=FP,
            )
            for index, chat in enumerate((OTHER_CHANNEL, OTHER_CHANNEL, TRUSTED))
        ],
    )


async def test_attempts_elsewhere_do_not_count_for_a_members_phone(
    db_session: AsyncSession,
) -> None:
    await _attempts_elsewhere(db_session)
    await _add(
        db_session,
        _member(fingerprint_hash=FP),
        IPSession(ip_hash=IP, telegram_user_id=55, channel_id=CHANNEL, action="approve"),
    )
    # 7 + 8 + 10 is under the note line; the 20 points for the attempts would pass it.
    result = await _check(
        db_session,
        fingerprint_hash=FP,
        ip_hash=IP,
        token_row=_token_row(username=None, photo=False),
    )
    assert result.decision == ADMIT
    assert "prior_blocks:3" in result.risk_factors
    assert not any(f.startswith("evasion_") for f in result.risk_factors)


@pytest.mark.parametrize("member_chat", [None, OTHER_CHANNEL])
async def test_attempts_elsewhere_hold_when_no_member_here_has_the_phone(
    db_session: AsyncSession, member_chat: int | None
) -> None:
    await _attempts_elsewhere(db_session)
    if member_chat is not None:
        await _add(db_session, _member(fingerprint_hash=FP, channel_id=member_chat))
    result = await _check(db_session, fingerprint_hash=FP)
    assert result.decision == HOLD
    assert "prior_blocks:3" in result.risk_factors


# --- 5: the second person on one address -----------------------------------------


@pytest.mark.parametrize(("chat", "counted"), [(OTHER_CHANNEL, False), (CHANNEL, True)])
async def test_ip_velocity_counts_this_chats_people(
    db_session: AsyncSession, chat: int, counted: bool
) -> None:
    await _add(
        db_session,
        IPSession(ip_hash=IP, telegram_user_id=55, channel_id=chat, action="approve"),
        IPSession(ip_hash=IP, telegram_user_id=JOINER, channel_id=CHANNEL, action="opened"),
    )
    result = await _check(db_session, ip_hash=IP)
    assert ("ip_velocity" in result.risk_factors) is counted
    assert await matching.check_ip_velocity(db_session, IP, CHANNEL) is counted
    assert await matching.check_ip_velocity(db_session, IP) is True


# --- 6: the typing-rhythm member pool --------------------------------------------


async def test_a_closer_typist_of_another_chat_is_not_in_the_pool(
    db_session: AsyncSession,
) -> None:
    banned, _ = await _rhythm_world(
        db_session, ban_overrides={"banned_at": datetime.now(UTC) - timedelta(days=10)}
    )
    await _add(
        db_session,
        _member(7000, channel_id=OTHER_CHANNEL, keystroke_profile=_typing(banned)),
    )
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_typing(banned))
    assert "rhythm_ranks_linked_ban" in result.risk_factors


async def test_members_of_another_chat_do_not_fill_the_pool(db_session: AsyncSession) -> None:
    banned, rng = await _rhythm_world(
        db_session,
        members=4,
        ban_overrides={"banned_at": datetime.now(UTC) - timedelta(days=10)},
    )
    await _add(
        db_session,
        *[
            _member(
                7000 + index,
                channel_id=OTHER_CHANNEL,
                keystroke_profile=_typing(_flights(rng)),
            )
            for index in range(25)
        ],
    )
    result = await _check(db_session, ip_hash=IP, keystroke_profile=_typing(banned))
    assert "rhythm_ranks_linked_ban" not in result.risk_factors


async def _selection_in_sql(session: AsyncSession, excluded: set[int]) -> list[int]:
    """The pool as it was selected before: every check in SQL, on this chat's members."""
    stored = Profile.keystroke_profile
    one_per_person = (
        select(func.max(Profile.id))
        .where(
            of_this_chat(Profile.channel_id, CHANNEL),
            Profile.status.in_(MEMBER_STATUSES),
            Profile.device_type == "desktop",
            Profile.telegram_user_id.not_in(excluded),
            func.coalesce(stored["capture_method"].as_string(), "key_events") == "key_events",
            stored["keystroke_count"].as_integer() >= MIN_RHYTHM_POSITIONS,
        )
        .group_by(Profile.telegram_user_id)
    )
    return list(
        await session.scalars(
            select(Profile.id)
            .where(Profile.id.in_(one_per_person))
            .order_by(Profile.created_at.desc(), Profile.id.desc())
            .limit(matching.RHYTHM_MAX_MEMBERS)
        )
    )


async def test_the_pool_is_the_same_as_the_one_selected_in_sql(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The primary chat also owns rows without a chat, so one person can hold several.
    monkeypatch.setattr(get_settings(), "channel_id", CHANNEL)
    rng = random.Random(6)
    start = datetime.now(UTC) - timedelta(days=30)
    rows = []
    for user_id in range(MEMBER, MEMBER + 90):
        for chat in rng.sample([CHANNEL, None, 0, OTHER_CHANNEL], rng.randint(1, 3)):
            for device in rng.sample(["desktop", "mobile"], rng.randint(1, 2)):
                method = rng.choice(["key_events"] * 4 + ["input_timing", None])
                profile = _typing(_flights(rng), device, method or "key_events")
                if method is None:
                    del profile["capture_method"]
                if rng.random() < 0.1:
                    profile["keystroke_count"] = 5
                rows.append(
                    _member(
                        user_id,
                        channel_id=chat,
                        device_type=device,
                        keystroke_profile=profile,
                        status=rng.choice(["approved"] * 4 + ["reverification_required", "held"]),
                        created_at=start + timedelta(minutes=rng.randrange(500)),
                    )
                )
    await _add(db_session, *rows)
    here = await db_session.scalar(
        select(func.count())
        .select_from(Profile)
        .where(or_(Profile.channel_id.in_([CHANNEL, 0]), Profile.channel_id.is_(None)))
    )
    assert here >= 100
    excluded = {MEMBER, MEMBER + 1}

    expected = await _selection_in_sql(db_session, excluded)
    pool = await matching._rhythm_member_pool(
        db_session,
        device_type="desktop",
        capture_method="key_events",
        excluded=excluded,
        channel_id=CHANNEL,
    )

    assert len(expected) == matching.RHYTHM_MAX_MEMBERS
    assert [profile.id for profile in pool] == expected


@pytest.mark.parametrize("channel", [CHANNEL, OTHER_CHANNEL, None])
async def test_copied_sample_candidates_are_those_of_one_coalesce_query(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, channel: int | None
) -> None:
    monkeypatch.setattr(get_settings(), "channel_id", CHANNEL)
    monkeypatch.setattr(matching, "COPIED_SAMPLE_ROWS", 30)
    rng = random.Random(9)
    now = datetime.now(UTC)
    rows = []
    for index in range(600):
        created = now - timedelta(minutes=rng.randrange(20 * 24 * 60))
        held = now - timedelta(minutes=rng.randrange(20 * 24 * 60))
        rows.append(
            _member(
                MEMBER + index,
                channel_id=rng.choice([CHANNEL, None, 0, OTHER_CHANNEL]),
                keystroke_profile={"row": index},
                created_at=created,
                held_at=held if rng.random() < 0.3 else None,
            )
        )
    await _add(db_session, *rows)
    written = func.coalesce(Profile.held_at, Profile.created_at)
    here = [] if channel is None else [of_this_chat(Profile.channel_id, channel)]
    expected = list(
        await db_session.scalars(
            select(Profile.keystroke_profile)
            .where(
                *here,
                Profile.telegram_user_id != MEMBER,
                written >= now - timedelta(days=matching.COPIED_SAMPLE_WINDOW_DAYS),
            )
            .order_by(written.desc(), Profile.id.desc())
            .limit(matching.COPIED_SAMPLE_ROWS)
        )
    )
    seen: list[dict] = []
    monkeypatch.setattr(matching, "copied_sample", lambda _probe, others: seen.extend(others))

    await matching._sample_was_copied(
        db_session, keystroke_profile={}, telegram_user_id=MEMBER, channel_id=channel
    )

    assert len(expected) == matching.COPIED_SAMPLE_ROWS
    assert seen == expected


async def test_the_pool_query_is_bounded_and_reads_no_json(db_session: AsyncSession) -> None:
    banned, _ = await _rhythm_world(db_session)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        ban = await db_session.scalar(select(Ban))
        ranked = await matching._rhythm_ranks_ban_first(
            db_session,
            ban=ban,
            keystroke_profile=_typing(banned),
            telegram_user_id=JOINER,
            channel_id=CHANNEL,
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert ranked is True
    [pool] = [s for s in statements if "profiles.telegram_user_id NOT IN" in s]
    assert "LIMIT" in pool
    assert "profiles.channel_id" in pool
    assert "JSON_EXTRACT" not in pool.upper()
