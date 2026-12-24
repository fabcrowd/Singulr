"""A person's state and device evidence belong to one chat: held, approved, banned, left."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from telegram import ChatMemberBanned, ChatMemberLeft, ChatMemberMember, ChatMemberRestricted
from telegram.error import BadRequest

from singulr.api.verify import _store_profile
from singulr.bot import handlers
from singulr.db import Base
from singulr.models import Ban, IPSession, Profile, StylometryProfile
from singulr.services.bans import record_ban
from singulr.services.identity import find_linked_members
from singulr.services.matching import _rhythm_ranks_ban_first
from singulr.services.reinstatement import local_unban
from singulr.services.retention import purge_old_data
from singulr.services.reverification import require_reverification
from singulr.services.watcher import find_watcher_matches
from tests import test_review_findings
from tests.test_ban_scoping import (
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    FP,
    IP,
    OTHER,
    OTHER_FP,
    OTHER_IP,
    OTHER_TOKEN,
    _add,
    _bans,
    _chain,
    _member_update,
    _profile,
    _SessionContext,
)
from tests.test_review_findings import (
    ADMIN_A,
    _admin_app,
    _app,
    _context,
    _query,
    _replies,
)

NO_RECORD = "I have no record of that person in this chat."
NOT_WAITING = "This person is no longer waiting. They can ask to join again."

db = test_review_findings.db


async def _verify(
    session: AsyncSession,
    user_id: int,
    channel_id: int,
    status: str,
    *,
    fingerprint: str = FP,
    token: str | None = None,
    ip: str = IP,
) -> None:
    """One verification attempt as the API stores it."""
    await _store_profile(
        session,
        SimpleNamespace(
            telegram_user_id=user_id,
            channel_id=channel_id,
            join_username=None,
            join_display_name=None,
        ),
        status=status,
        device_type="desktop",
        fingerprint_hash=fingerprint,
        device_token_hash=token,
        keystroke_profile={},
        ip_hash=ip,
        fingerprint_confidence=None,
    )


async def _held(chat: int) -> list[int]:
    return [user_id for _, user_id, _ in await handlers._held_people([chat])]


async def _statuses(session: AsyncSession, user_id: int) -> dict[int | None, str]:
    rows = await session.execute(
        select(Profile.channel_id, Profile.status).where(Profile.telegram_user_id == user_id)
    )
    return dict(rows.all())


async def _press(data: str, user_id: int, app: MagicMock) -> MagicMock:
    update, context = _query(data, user_id, app)
    await handlers.on_callback(update, context)
    return update


# --- 1 and 2: /held lists everyone held here ------------------------------------


async def test_a_member_elsewhere_who_is_held_here_is_listed(db: AsyncSession) -> None:
    await _verify(db, 1, CHANNEL_B, "approved")
    await _verify(db, 1, CHANNEL_A, "held")
    assert await _held(CHANNEL_A) == [1]
    assert await _statuses(db, 1) == {CHANNEL_A: "held", CHANNEL_B: "approved"}


async def test_joining_another_chat_leaves_the_person_held_here(db: AsyncSession) -> None:
    await _verify(db, 2, CHANNEL_A, "held")
    await _verify(db, 2, CHANNEL_B, "approved")
    assert await _held(CHANNEL_A) == [2]


async def test_every_person_the_digest_counts_is_in_held(db: AsyncSession) -> None:
    for user_id in range(1, 13):
        await _verify(db, user_id, CHANNEL_B, "approved")
        await _verify(db, user_id, CHANNEL_A, "held")
    assert await _held(CHANNEL_A) == list(range(1, 13))


# --- 3: people who are no longer waiting drop out -------------------------------


def _state_update(old: type, new: type):
    """A chat_member update; a restricted state here is someone who is not in the chat."""
    change = _member_update(ChatMemberMember, ChatMemberLeft).chat_member
    user = change.new_chat_member.user

    def state(kind: type):
        if kind is ChatMemberBanned:
            until = datetime.now(UTC) + timedelta(days=1)
            return ChatMemberBanned(user=user, until_date=until)
        if kind is ChatMemberRestricted:
            return SimpleNamespace(status="restricted", is_member=False, user=user)
        return kind(user=user)

    return SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=change.chat,
            from_user=change.from_user,
            old_chat_member=state(old),
            new_chat_member=state(new),
        )
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (ChatMemberRestricted, ChatMemberLeft),
        (ChatMemberMember, ChatMemberLeft),
        (ChatMemberRestricted, ChatMemberBanned),
    ],
    ids=["left", "member_left", "removed_for_a_while"],
)
async def test_a_held_person_who_leaves_drops_out(db: AsyncSession, old: type, new: type) -> None:
    await _add(
        db,
        _profile(BANNED, status="held"),
        _profile(BANNED, channel_id=CHANNEL_B, status="held"),
    )
    await handlers.on_chat_member(_state_update(old, new), _context(_app()))
    assert await _statuses(db, BANNED) == {CHANNEL_A: "left", CHANNEL_B: "held"}
    assert await _held(CHANNEL_A) == []


async def test_a_member_who_leaves_stays_as_they_were(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED))
    await handlers.on_chat_member(
        _state_update(ChatMemberMember, ChatMemberLeft), _context(_app())
    )
    assert await _statuses(db, BANNED) == {CHANNEL_A: "approved"}


@pytest.mark.parametrize("prefix", ["approve", "permit"])
async def test_approving_someone_who_no_longer_waits(db: AsyncSession, prefix: str) -> None:
    await _add(db, _profile(BANNED, status="held"))
    app = _admin_app()
    app.bot.approve_chat_join_request.side_effect = BadRequest("Hide_requester_missing")
    update = await _press(f"{prefix}_{CHANNEL_A}_{BANNED}", ADMIN_A, app)
    assert _replies(update) == [NOT_WAITING]
    assert await _statuses(db, BANNED) == {CHANNEL_A: "left"}
    assert await _held(CHANNEL_A) == []


@pytest.mark.parametrize(
    ("days", "listed"), [(13, True), (15, False)], ids=["recent", "expired"]
)
async def test_old_held_entries_drop_out(db: AsyncSession, days: int, listed: bool) -> None:
    created = datetime.now(UTC) - timedelta(days=days)
    await _add(db, _profile(BANNED, status="held", created_at=created))
    assert await _held(CHANNEL_A) == ([BANNED] if listed else [])


async def test_held_again_counts_from_the_new_attempt(db: AsyncSession) -> None:
    created = datetime.now(UTC) - timedelta(days=60)
    await _add(db, _profile(BANNED, status="left", created_at=created))
    await _verify(db, BANNED, CHANNEL_A, "held")
    assert await _held(CHANNEL_A) == [BANNED]


# --- 4: a ban carries only what this chat received ------------------------------


async def test_a_ban_carries_no_other_chats_evidence(db: AsyncSession) -> None:
    await _verify(db, 3, CHANNEL_B, "approved", fingerprint=OTHER_FP, token=OTHER_TOKEN, ip=OTHER_IP)
    await record_ban(
        db, telegram_user_id=3, channel_id=CHANNEL_A, fingerprint_hash=FP, ip_hash=IP
    )
    written = [
        (ban.channel_id, ban.fingerprint_hash, ban.ip_hash, ban.device_token_hash)
        for ban in await _bans(db)
    ]
    assert written == [(CHANNEL_A, FP, IP, None)]


# --- 5: the profile row of this chat is the lasting record ----------------------


@pytest.mark.parametrize("status", ["held", "approved"])
async def test_an_old_card_still_knows_the_person(db: AsyncSession, status: str) -> None:
    await _verify(db, BANNED, CHANNEL_A, status)
    await _verify(db, BANNED, CHANNEL_B, "approved")
    await purge_old_data(lambda: _SessionContext(db))
    update = await _press(f"ban_{CHANNEL_A}_{BANNED}", ADMIN_A, _admin_app())
    assert "choose category" in _replies(update)[0]


# --- 6: an admin's Approve links and publishes like an automatic admission ------


@pytest.fixture
def register(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock()
    monkeypatch.setattr(
        "singulr.services.blockchain.ChainClient.register_fingerprint", mock
    )
    return mock


async def test_admin_approve_links_and_publishes(db: AsyncSession, register: AsyncMock) -> None:
    await _add(
        db,
        _profile(BANNED, status="held"),
        _profile(OTHER, fingerprint_hash=OTHER_FP, identity_id="idOther"),
    )
    await _press(f"permit_{CHANNEL_A}_{BANNED}", ADMIN_A, _admin_app())
    identity = await db.scalar(
        select(Profile.identity_id).where(Profile.telegram_user_id == BANNED)
    )
    assert identity == "idOther"
    register.assert_awaited_once_with(FP, CHANNEL_A)


async def test_admin_approve_never_publishes_the_fallback_id(
    db: AsyncSession, register: AsyncMock
) -> None:
    from singulr.models import VerificationToken
    from singulr.services.hashing import hash_fingerprint

    await _add(
        db,
        _profile(BANNED, status="held", fingerprint_hash=hash_fingerprint("fb_shared")),
        VerificationToken(
            token="t1",
            telegram_user_id=BANNED,
            channel_id=CHANNEL_A,
            expires_at=datetime.now(UTC),
            bound_visitor_id="fb_shared",
        ),
    )
    await _press(f"permit_{CHANNEL_A}_{BANNED}", ADMIN_A, _admin_app())
    register.assert_not_awaited()
    assert await db.scalar(select(Profile.identity_id)) is not None


# --- 7 and 8: bans and unbans stay in their chat --------------------------------


async def test_an_unban_leaves_the_person_out_of_this_chat_only(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED), _profile(BANNED, channel_id=CHANNEL_B))
    app = _app()
    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned), _context(app)
    )
    await handlers.on_chat_member(_member_update(ChatMemberBanned, ChatMemberLeft), _context(app))
    assert await _statuses(db, BANNED) == {CHANNEL_A: "left", CHANNEL_B: "approved"}
    assert await _held(CHANNEL_A) == []


async def test_an_operator_unban_leaves_every_chat_as_left(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED), _profile(BANNED, channel_id=CHANNEL_B))
    for channel_id in (CHANNEL_A, CHANNEL_B):
        await record_ban(db, telegram_user_id=BANNED, channel_id=channel_id)
    await local_unban(db, _chain(), telegram_user_id=BANNED)
    assert await _statuses(db, BANNED) == {CHANNEL_A: "left", CHANNEL_B: "left"}


async def test_a_ban_here_changes_nothing_elsewhere(db: AsyncSession) -> None:
    await _add(db, _profile(BANNED), _profile(BANNED, channel_id=CHANNEL_B))
    await record_ban(db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    assert await _statuses(db, BANNED) == {CHANNEL_A: "banned", CHANNEL_B: "approved"}


async def test_reverify_flags_member_rows_only(db: AsyncSession) -> None:
    await _add(
        db,
        _profile(BANNED, status="banned"),
        _profile(BANNED, channel_id=CHANNEL_B),
    )
    await require_reverification(db, BANNED)
    assert await _statuses(db, BANNED) == {
        CHANNEL_A: "banned",
        CHANNEL_B: "reverification_required",
    }


# --- what this chat shows, and what the whole deployment compares ---------------


async def test_linked_members_come_from_this_chats_evidence(db: AsyncSession) -> None:
    await _add(
        db,
        _profile(BANNED, device_token_hash=None, ip_hash=None),
        _profile(BANNED, channel_id=CHANNEL_B, fingerprint_hash=OTHER_FP, ip_hash=OTHER_IP,
                 device_token_hash=OTHER_TOKEN),
        _profile(OTHER, fingerprint_hash=OTHER_FP, ip_hash=OTHER_IP,
                 device_token_hash=OTHER_TOKEN),
    )
    assert await find_linked_members(db, BANNED, CHANNEL_A) == []


async def test_an_admission_known_only_from_sessions_is_still_listed(db: AsyncSession) -> None:
    """A row from before chats had their own records names one chat only."""
    await _add(
        db,
        _profile(BANNED),
        _profile(OTHER, channel_id=CHANNEL_B, username_snapshot="elsewhere",
                 device_token_hash=OTHER_TOKEN),
        IPSession(ip_hash=IP, telegram_user_id=OTHER, channel_id=CHANNEL_A,
                  action="approve", fingerprint_hash=FP),
    )
    assert await find_linked_members(db, BANNED, CHANNEL_A) == [
        (OTHER, None, "same device model and IP address")
    ]


async def test_one_person_in_two_chats_counts_once_in_the_rhythm_pool(db: AsyncSession) -> None:
    def rhythm(offset: int) -> dict:
        return {
            "device_type": "desktop",
            "capture_method": "key_events",
            "keystroke_count": 40,
            "holds": [90 + offset + (step % 5) * 7 for step in range(40)],
            "flights": [80 + offset + (step % 7) * 11 for step in range(40)],
        }

    await _add(
        db,
        _profile(BANNED, status="banned", keystroke_profile=rhythm(0)),
        *[
            _profile(user_id, channel_id=chat, keystroke_profile=rhythm(200 + user_id))
            for user_id in range(1, 11)
            for chat in (CHANNEL_A, CHANNEL_B)
        ],
    )
    ban = Ban(telegram_user_id=BANNED, channel_id=CHANNEL_A, fingerprint_hash=FP)
    seen: list[dict] = []

    def similarity(_mine: dict, theirs: dict) -> float:
        seen.append(theirs)
        return 1.0 if theirs == rhythm(0) else 0.1

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("singulr.services.matching.comparable_rhythm_similarity", similarity)
        ranked = await _rhythm_ranks_ban_first(
            db, ban=ban, keystroke_profile=rhythm(0), telegram_user_id=OTHER
        )
    assert len(seen) == 11
    assert ranked is False


async def test_banned_elsewhere_is_still_watched_as_a_member_here(db: AsyncSession) -> None:
    def style(value: float) -> dict:
        return {"avg_word_length": value, "avg_sentence_length": 10.0 - value}

    await _add(
        db,
        _profile(OTHER, channel_id=CHANNEL_B),
        _profile(OTHER, status="banned"),
        Ban(telegram_user_id=OTHER, channel_id=CHANNEL_A, fingerprint_hash=OTHER_FP, shared=False),
        Ban(telegram_user_id=BANNED, channel_id=CHANNEL_B, fingerprint_hash=FP),
        StylometryProfile(telegram_user_id=OTHER, feature_vector=style(5.0), message_count=9),
        StylometryProfile(telegram_user_id=BANNED, feature_vector=style(5.0), message_count=9),
        *[
            StylometryProfile(
                telegram_user_id=user_id, feature_vector=style(1.0), message_count=9
            )
            for user_id in range(1, 25)
        ],
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "singulr.services.watcher.stylometry_similarity",
            lambda a, b: 1.0 if a == b else 0.1,
        )
        matches = await find_watcher_matches(db, chain=MagicMock(reads_required=False))
    assert [(m["user_id"], m["channel_id"]) for m in matches] == [(OTHER, CHANNEL_B)]


async def test_a_message_here_renames_only_this_chats_record(db: AsyncSession) -> None:
    await _add(
        db,
        _profile(BANNED, username_snapshot="here"),
        _profile(BANNED, channel_id=CHANNEL_B, username_snapshot="secret_elsewhere"),
    )
    update = MagicMock()
    update.effective_message.text = "This message is long enough to build a style profile."
    update.effective_message.message_id = 7
    update.effective_user = SimpleNamespace(
        id=BANNED, username="now", first_name="N", last_name=None
    )
    update.effective_chat.id = CHANNEL_A
    app = _app()
    await handlers.on_channel_message(update, _context(app))
    rows = await db.execute(select(Profile.channel_id, Profile.username_snapshot))
    assert dict(rows.all()) == {CHANNEL_A: "now", CHANNEL_B: "secret_elsewhere"}
    assert all(
        "secret_elsewhere" not in call.kwargs.get("text", "")
        for call in app.bot.send_message.await_args_list
    )


# --- the migration ---------------------------------------------------------------

# The profiles table as it was deployed, before the chat became part of the key.
_OLD_PROFILES = """
CREATE TABLE profiles (
    id INTEGER NOT NULL,
    telegram_user_id BIGINT NOT NULL,
    fingerprint_hash VARCHAR(66) NOT NULL,
    keystroke_profile JSON NOT NULL,
    device_type VARCHAR(16) NOT NULL,
    ip_hash VARCHAR(66),
    status VARCHAR(32) NOT NULL,
    created_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_profiles_user_device UNIQUE (telegram_user_id, device_type)
)
"""
_OLD_ROW = (
    "INSERT INTO profiles (id, telegram_user_id, fingerprint_hash, keystroke_profile, "
    "device_type, status) VALUES (7, 1, 'fp', '{}', 'desktop', 'held')"
)


async def _old_database(path) -> object:
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("DROP TABLE profiles"))
        await conn.execute(text(_OLD_PROFILES))
        await conn.execute(text(_OLD_ROW))
    return engine


async def _migrate(engine) -> None:
    from singulr.db import _apply_schema_patches

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _apply_schema_patches(conn)


async def _shape(engine) -> tuple:
    """Columns and indexes of the profiles table."""
    async with engine.connect() as conn:

        async def rows(statement: str) -> list[tuple]:
            return [tuple(row) for row in (await conn.execute(text(statement))).fetchall()]

        columns = sorted(row[1:] for row in await rows("PRAGMA table_info(profiles)"))
        indexes = []
        for _, name, unique, origin, _partial in await rows("PRAGMA index_list(profiles)"):
            keys = tuple(row[2] for row in await rows(f"PRAGMA index_info({name})"))
            label = None if origin == "u" else name
            indexes.append((keys, unique, origin, label or ""))
        tables = await rows("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
    return columns, sorted(indexes), tables


async def test_a_migrated_database_matches_a_fresh_one(tmp_path) -> None:
    fresh = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}")
    old = await _old_database(tmp_path / "old.db")
    try:
        await _migrate(fresh)
        await _migrate(old)
        await _migrate(old)
        assert await _shape(old) == await _shape(fresh)
        sessions = async_sessionmaker(old, class_=AsyncSession, expire_on_commit=False)
        async with sessions() as session:
            kept = await session.get(Profile, 7)
            assert (kept.telegram_user_id, kept.status, kept.channel_id) == (1, "held", None)
            await _add(
                session,
                _profile(5, channel_id=CHANNEL_A),
                _profile(5, channel_id=CHANNEL_B),
            )
    finally:
        await fresh.dispose()
        await old.dispose()


async def test_a_failed_rebuild_changes_nothing(tmp_path, monkeypatch) -> None:
    from sqlalchemy.schema import CreateIndex

    old = await _old_database(tmp_path / "old.db")
    before = await _shape(old)
    try:

        def broken(*_args, **_kwargs):
            raise RuntimeError("disk full")

        monkeypatch.setattr("singulr.db.CreateIndex", broken, raising=False)
        with pytest.raises(RuntimeError, match="disk full"):
            await _migrate(old)
        after = await _shape(old)
        assert (after[1], after[2]) == (before[1], before[2])
        monkeypatch.setattr("singulr.db.CreateIndex", CreateIndex, raising=False)
        async with old.connect() as conn:
            assert (await conn.execute(text("SELECT COUNT(*) FROM profiles"))).scalar() == 1
    finally:
        await old.dispose()
