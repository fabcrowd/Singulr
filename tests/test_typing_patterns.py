"""R9d: lining up edited copies, and the stored timing patterns it reads."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import Base, SessionLocal, _apply_schema_patches
from singulr.models import IPSession, Profile, TypingPattern
from singulr.services.chat_migration import move_chat
from singulr.services.copy_match import (
    MIN_ALIGNED_GAPS,
    Pattern,
    encode,
    find_copy,
    is_copy,
    pattern_from_events,
    pattern_from_profile,
)
from singulr.services.hashing import hash_device_token
from singulr.services.keystroke import build_keystroke_profile
from singulr.services.pattern_store import (
    PATTERN_ROWS,
    backfill_patterns,
    keep_pattern,
    pattern_row,
    recent_patterns,
)
from singulr.services.retention import purge_old_data
from singulr.services.tokens import create_token
from tests.test_device_profile import address  # noqa: F401 - fixture
from tests.test_engine_rules import CHANNEL, OTHER_CHANNEL, _ban, _member
from tests.verify_helpers import challenge_proof_for

_LENGTH = len(VERIFICATION_SENTENCE)


def _sample(seed: int, length: int = _LENGTH) -> list[dict]:
    """Key events of one made-up typist: each position has its own gap."""
    rng = random.Random(seed)
    events, down = [], 0.0
    for index in range(length):
        down += rng.lognormvariate(math.log(180), 0.5) if index else 0.0
        events.append({"key": "a", "down": round(down, 1), "up": round(down + 70, 1)})
    return events


def _times(events: list[dict]) -> list[float]:
    return [event["down"] for event in events]


def _events(downs: list[float]) -> list[dict]:
    return [{"key": "a", "down": down, "up": down + 70} for down in downs]


def _edited(events: list[dict], edit: str, count: int, scale: float = 1.0) -> list[dict]:
    downs = [down * scale for down in _times(events)]
    for number in range(count):
        at = (number + 1) * len(downs) // (count + 1)
        if edit == "removed":
            del downs[at]
        else:
            downs.insert(at, (downs[at - 1] + downs[at]) / 2)
    return _events(downs)


@pytest.mark.parametrize("scale", [1.0, 1.25])
@pytest.mark.parametrize("count", [1, 2, 3])
@pytest.mark.parametrize("edit", ["removed", "added"])
def test_an_edited_copy_is_found(edit: str, count: int, scale: float) -> None:
    original = pattern_from_events(_sample(1))
    copy = pattern_from_events(_edited(_sample(1), edit, count, scale))

    assert is_copy(copy, original)
    assert is_copy(original, copy)


@pytest.mark.parametrize("dropped", ["down", "client"])
def test_an_edited_copy_is_found_on_either_list_alone(dropped: str) -> None:
    original = pattern_from_events(_sample(1))
    copy = pattern_from_events(_edited(_sample(1), "added", 3))
    kept = {"down": copy.down, "client": copy.client, dropped: b"\x80" * len(copy.down)}

    assert is_copy(Pattern(**kept), original)


def test_unrelated_samples_are_not_copies() -> None:
    patterns = [pattern_from_events(_sample(seed)) for seed in range(40)]

    assert not any(
        is_copy(first, second)
        for index, first in enumerate(patterns)
        for second in patterns[index + 1 :]
    )


def test_a_short_sample_is_compared_in_place_only() -> None:
    short = _sample(1, MIN_ALIGNED_GAPS - 5)
    original = pattern_from_events(short)

    assert is_copy(pattern_from_events(short), original)
    assert not is_copy(pattern_from_events(_edited(short, "removed", 1)), original)
    tiny = pattern_from_events(_sample(1, 15))
    assert not is_copy(tiny, tiny)


def _alike_sample(seed: int, length: int) -> list[dict]:
    """``_sample(1)`` with each gap changed by about 5%: another person with the same shape."""
    rng = random.Random(seed)
    downs = _times(_sample(1, length))
    out = [0.0]
    for index in range(1, length):
        out.append(out[-1] + (downs[index] - downs[index - 1]) * rng.lognormvariate(0, 0.05))
    return _events([round(down, 1) for down in out])


@pytest.mark.parametrize("length", [21, 31, MIN_ALIGNED_GAPS])
def test_a_short_sample_counts_only_when_nearly_identical(length: int) -> None:
    original = pattern_from_events(_sample(1, length))

    assert not is_copy(pattern_from_events(_alike_sample(7, length)), original)
    for scale in (1.0, 0.8, 1.25):
        copy = _events([round(down * scale, 1) for down in _times(_sample(1, length))])
        assert is_copy(pattern_from_events(copy), original)


def test_a_full_sample_that_close_is_still_a_copy() -> None:
    original = pattern_from_events(_sample(1, MIN_ALIGNED_GAPS + 1))

    assert is_copy(pattern_from_events(_alike_sample(7, MIN_ALIGNED_GAPS + 1)), original)


@pytest.mark.parametrize(
    "gaps",
    [
        None,
        "text",
        [],
        [0.0] * 60,
        [100.0] * 60,
        [None, "x", math.nan, math.inf, -1.0, 0.0] * 10,
        [1e308, 1e-308] * 30,
        [10**400, 1] * 30,
    ],
)
def test_unusable_and_absurd_values_never_raise(gaps) -> None:
    good = pattern_from_events(_sample(1))
    odd = Pattern(encode(gaps), encode(gaps))

    assert not is_copy(odd, good)
    assert not is_copy(good, odd)


def test_a_pattern_is_one_byte_per_gap() -> None:
    pattern = pattern_from_events(_sample(1))

    assert len(pattern.down) == len(pattern.client) == _LENGTH


def _row(user_id: int, *, days: float = 1, channel_id: int | None = CHANNEL, seed: int = 1):
    return pattern_row(
        pattern_from_events(_sample(seed)),
        telegram_user_id=user_id,
        channel_id=channel_id,
        created_at=datetime.now(UTC) - timedelta(days=days),
    )


async def test_only_other_accounts_of_this_chat_and_week_are_read(
    db_session: AsyncSession,
) -> None:
    db_session.add_all(
        [
            _row(1, seed=1),
            _row(2, seed=2, days=8),
            _row(3, seed=3, channel_id=OTHER_CHANNEL),
            _row(4, seed=4),
        ]
    )
    await db_session.commit()

    read = await recent_patterns(db_session, telegram_user_id=4, channel_id=CHANNEL)

    assert [pattern.down for pattern in read] == [pattern_from_events(_sample(1)).down]


async def test_the_newest_patterns_are_read(db_session: AsyncSession) -> None:
    db_session.add_all([_row(n, days=n / 100) for n in range(1, PATTERN_ROWS + 20)])
    await db_session.commit()

    read = await recent_patterns(db_session, telegram_user_id=0, channel_id=CHANNEL)

    assert len(read) == PATTERN_ROWS


async def test_a_row_without_a_chat_belongs_to_the_primary_chat(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "channel_id", CHANNEL)
    db_session.add(_row(1, channel_id=None))
    await db_session.commit()

    assert await recent_patterns(db_session, telegram_user_id=2, channel_id=CHANNEL)


async def _keep(session, user_id: int, seed: int, *, days: float, channel_id=CHANNEL) -> None:
    await keep_pattern(
        session,
        pattern_from_events(_sample(seed)),
        telegram_user_id=user_id,
        channel_id=channel_id,
        created_at=datetime.now(UTC) - timedelta(days=days),
    )
    await session.commit()


async def _stored(session, user_id: int) -> list[bytes]:
    """The down gaps an account has stored, oldest first."""
    rows = await session.scalars(
        select(TypingPattern.down_gaps)
        .where(TypingPattern.telegram_user_id == user_id)
        .order_by(TypingPattern.created_at, TypingPattern.id)
    )
    return list(rows)


def _downs(*seeds: int) -> list[bytes]:
    return [pattern_from_events(_sample(seed)).down for seed in seeds]


async def test_one_account_cannot_push_another_sample_out(
    api_client, db_session, address  # noqa: F811
) -> None:
    await _keep(db_session, 71, 1, days=2)
    for number in range(PATTERN_ROWS):
        await _keep(db_session, 72, 100 + number, days=1 - number / 1000)

    address("10.9.0.3")
    assert await _submit(api_client, db_session, 73) == "pending"


async def test_an_account_keeps_its_first_and_newest_pattern(db_session: AsyncSession) -> None:
    for seed, days in ((1, 4), (2, 3), (3, 2), (4, 1)):
        await _keep(db_session, 71, seed, days=days)

    assert await _stored(db_session, 71) == _downs(1, 4)
    read = await recent_patterns(db_session, telegram_user_id=73, channel_id=CHANNEL)
    assert find_copy(pattern_from_events(_sample(1)), read)


async def test_each_community_keeps_its_own_two(db_session: AsyncSession) -> None:
    for seed, days in ((1, 4), (2, 3), (3, 2)):
        await _keep(db_session, 71, seed, days=days)
    await _keep(db_session, 71, 4, days=1, channel_id=OTHER_CHANNEL)

    assert await _stored(db_session, 71) == _downs(1, 3, 4)


async def test_after_the_clean_up_the_oldest_left_is_the_first(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'two.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            await _keep(session, 71, 1, days=7.1)
            await _keep(session, 71, 2, days=2)

        await purge_old_data(factory)

        async with factory() as session:
            await _keep(session, 71, 3, days=1)
            await _keep(session, 71, 4, days=0)
            assert await _stored(session, 71) == _downs(2, 4)
    finally:
        await engine.dispose()


async def test_a_moved_chat_keeps_two_patterns_per_account(app_db) -> None:
    async with SessionLocal() as session:
        for seed, days, chat in (
            (1, 4, CHANNEL), (2, 3, OTHER_CHANNEL), (3, 2, CHANNEL), (4, 1, OTHER_CHANNEL)
        ):
            await _keep(session, 71, seed, days=days, channel_id=chat)

    await move_chat(CHANNEL, OTHER_CHANNEL)

    async with SessionLocal() as session:
        assert await _stored(session, 71) == _downs(1, 4)


async def test_the_backfill_keeps_first_and_newest(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "channel_id", CHANNEL)
    now = datetime.now(UTC)
    # A profile without a chat belongs to the primary one: three samples of one account there.
    for seed, days, device, chat in (
        (1, 3, "desktop", None), (2, 2, "mobile", CHANNEL), (3, 1, "desktop", CHANNEL)
    ):
        db_session.add(
            _member(
                71,
                channel_id=chat,
                device_type=device,
                created_at=now - timedelta(days=days),
                keystroke_profile=build_keystroke_profile(_sample(seed), "desktop"),
            )
        )
    await db_session.commit()

    assert await backfill_patterns(db_session) == 2

    stored = await db_session.scalars(
        select(TypingPattern.created_at).order_by(TypingPattern.created_at)
    )
    assert [round((now.replace(tzinfo=None) - at).total_seconds() / 86400) for at in stored] == [3, 1]


async def test_the_clean_up_deletes_patterns_after_a_week(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'trim.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            session.add_all([_row(1, days=6.9), _row(2, days=7.1)])
            await session.commit()

        removed = await purge_old_data(factory)

        async with factory() as session:
            left = (await session.scalars(select(TypingPattern.telegram_user_id))).all()
        assert removed["typing_patterns"] == 1
        assert left == [1]
    finally:
        await engine.dispose()


async def test_the_migration_adds_the_table_once_and_keeps_old_samples(tmp_path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    events = _sample(1)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("DROP TABLE typing_patterns"))
        async with factory() as session:
            old = datetime.now(UTC) - timedelta(days=9)
            profile = build_keystroke_profile(events, "desktop")
            session.add_all(
                [
                    _member(1, keystroke_profile=profile),
                    _member(2, keystroke_profile=profile, created_at=old),
                    _member(3, keystroke_profile={}),
                ]
            )
            await session.commit()

        added = []
        for _ in range(2):
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await _apply_schema_patches(conn)
            async with factory() as session:
                added.append(await backfill_patterns(session))

        assert added == [1, 0]
        async with factory() as session:
            [stored] = await recent_patterns(session, telegram_user_id=9, channel_id=CHANNEL)
        # Thinned to 64 positions before patterns were kept: still found, edited ones not.
        assert stored.sampled
        assert is_copy(pattern_from_events(events), stored)
        assert not is_copy(pattern_from_events(_sample(2)), stored)
        async with engine.connect() as conn:
            plan = (
                await conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT down_gaps FROM typing_patterns "
                        "WHERE channel_id = -1 AND created_at >= '2026-01-01' "
                        "ORDER BY created_at DESC LIMIT 100"
                    )
                )
            ).fetchall()
        assert "ix_typing_patterns_chat" in " ".join(str(row[-1]) for row in plan)
    finally:
        await engine.dispose()


async def test_a_short_old_sample_is_backfilled_whole(db_session: AsyncSession) -> None:
    profile = build_keystroke_profile(_sample(1, 30), "mobile")
    db_session.add(_member(1, keystroke_profile=profile))
    await db_session.commit()

    await backfill_patterns(db_session)

    [stored] = await recent_patterns(db_session, telegram_user_id=9, channel_id=CHANNEL)
    assert stored == pattern_from_profile(profile)


# --- through the API ----------------------------------------------------------


async def _submit(client, db_session, user_id: int, **extra) -> str:
    """Precheck and submit on a device of this account's own."""
    token = await create_token(db_session, telegram_user_id=user_id, channel_id=CHANNEL)
    visitor = f"visitor-{user_id}"
    proof = await challenge_proof_for(client, token, visitor_id=visitor)
    body = {
        "token": token,
        "visitor_id": visitor,
        "device_type": "desktop",
        "typed_text": VERIFICATION_SENTENCE,
        "keystrokes": _sample(1),
        "privacy_accepted": True,
        "env_flags": {},
        "challenge_proof": proof,
        **extra,
    }
    response = await client.post("/api/verify/submit", json=body)
    assert response.status_code == 200, response.text
    return response.json()["decision"]


async def test_a_sample_first_sent_by_a_denied_account_is_held_for_the_next(
    api_client, db_session, address  # noqa: F811
) -> None:
    # The first account is denied for another reason: its browser is on a ban.
    token = "9b2e6c1a-0d4f-4a7e-9c3b-5f1e2d3c4b5a"
    db_session.add(_ban(device_token_hash=hash_device_token(token), ip_hash=None))
    await db_session.commit()
    first = await _submit(api_client, db_session, 71, device_token=token)
    assert first == "block"
    assert await db_session.scalar(select(Profile).where(Profile.telegram_user_id == 71)) is None

    address("10.9.0.2")
    second = await _submit(api_client, db_session, 72)

    assert second == "pending"
    rows = (await db_session.scalars(select(TypingPattern).order_by(TypingPattern.id))).all()
    assert [row.telegram_user_id for row in rows] == [71, 72]
    assert rows[0].down_gaps == rows[1].down_gaps
    actions = await db_session.scalars(
        select(IPSession.action).where(IPSession.action != "opened").order_by(IPSession.id)
    )
    assert actions.all() == ["block", "pending"]


async def test_an_admitted_attempt_leaves_a_pattern(
    api_client, db_session, address  # noqa: F811
) -> None:
    assert await _submit(api_client, db_session, 81) == "approve"

    [row] = (await db_session.scalars(select(TypingPattern))).all()
    assert (row.telegram_user_id, row.channel_id, len(row.down_gaps)) == (81, CHANNEL, _LENGTH)
