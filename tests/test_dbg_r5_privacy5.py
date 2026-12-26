"""Round 5 deep debugging: what is published and kept matches what people are told."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from singulr import db
from singulr.bot import appeals
from singulr.config import get_settings
from singulr.models import Ban, Profile, TypingPattern, VerificationToken
from singulr.services import admission, retention
from singulr.services.channel_policy import (
    get_effective_channel_policy,
    upsert_channel_security_settings,
)
from singulr.services.hashing import hash_fingerprint
from singulr.services.matching import Decision, check_known_bad
from singulr.services.reinstatement import create_appeal
from tests.test_dbg_r3_appealclear import (
    ADMIN,
    CHAT,
    FP,
    IP,
    OWN_TOKEN,
    TRUSTED,
    USER,
    VILLAIN,
    VILLAIN_TOKEN,
    _ban,
    _chain,
    _join,
)

ROOT = Path(__file__).resolve().parent.parent
MEMBER_CHAT = -1001000000555


def _words(text: str) -> str:
    return " ".join(text.split())


async def _notices(client: httpx.AsyncClient) -> dict[str, str]:
    """The three texts a person or an operator reads about the data."""
    return {
        "/privacy": _words((await client.get("/privacy")).text),
        "/terms": _words((await client.get("/terms")).text),
        "docs/TERMS.md": _words((ROOT / "docs" / "TERMS.md").read_text(encoding="utf-8")),
    }


@pytest.mark.parametrize(("mode", "published"), [("off", 0), ("read", 0), ("read_write", 1)])
async def test_only_a_community_that_shares_publishes_its_members(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str, published: int
) -> None:
    await upsert_channel_security_settings(
        db_session,
        channel_id=MEMBER_CHAT,
        preset="balanced",
        evasion_mode="high_only",
        admin_ops_chat_id=None,
        network_registry_mode=mode,
    )
    policy = await get_effective_channel_policy(db_session, MEMBER_CHAT)
    monkeypatch.setattr(admission, "resolve_identity", AsyncMock())
    chain = MagicMock()
    chain.register_fingerprint = AsyncMock()

    await admission.record_admission(
        db_session,
        chain,
        telegram_user_id=1,
        channel_id=MEMBER_CHAT,
        policy=policy,
        fingerprint_hash="0xabc",
        device_token_hash=None,
        publishable=True,
    )

    assert chain.register_fingerprint.await_count == published


async def test_the_notices_say_what_admission_publishes(api_client: httpx.AsyncClient) -> None:
    for name, text in (await _notices(api_client)).items():
        assert "let into a community that shares its bans" in text, name
        assert "public and cannot be deleted" in text, name


async def test_the_notices_name_the_browser_identifier(api_client: httpx.AsyncClient) -> None:
    for name, text in (await _notices(api_client)).items():
        assert "random identifier" in text, name
        assert "browser's storage" in text, name
        assert "second account in the same browser" in text, name
        assert "until you clear the site's data" in text, name
        assert "with your profile and any ban record" in text, name


async def test_the_notices_say_what_outlasts_the_usual_periods(
    api_client: httpx.AsyncClient,
) -> None:
    for name, text in (await _notices(api_client)).items():
        assert "newest logged message of each person in each chat" in text, name
        assert "until your account is banned again" in text, name
        assert "link you never use is closed after 14 days" in text, name


async def test_a_blocked_script_link_keeps_only_what_the_watcher_reads(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONTRACT_ADDRESS", "0x" + "1" * 40)
    monkeypatch.setenv("WALLET_PRIVATE_KEY", "0x" + "1" * 64)
    get_settings.cache_clear()
    monkeypatch.setattr(retention, "RETENTION_BATCH_SIZE", 2)
    now = datetime.now(UTC)
    links = {f"old{i}": now - timedelta(days=400) for i in range(3)}
    links["recent"] = now - timedelta(days=2)
    db_session.add_all(
        VerificationToken(
            token=name,
            telegram_user_id=7,
            channel_id=MEMBER_CHAT,
            expires_at=expired,
            used=True,
            bound_visitor_id="fb_abc",
            join_username="alice",
            join_display_name="Alice Example",
            join_language_code="en",
            join_has_profile_photo=True,
            join_channel_title="Harbor",
            social_profile_cache={"username": "alice"},
            social_analyzed_at=expired,
            verify_challenge_secret="secret",
        )
        for name, expired in links.items()
    )
    await db_session.commit()

    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    await retention.purge_old_data(factory)

    async with factory() as session:
        rows = {row.token: row for row in await session.scalars(select(VerificationToken))}
    assert set(rows) == set(links)
    for name, row in rows.items():
        personal = (
            row.join_username,
            row.join_display_name,
            row.join_language_code,
            row.join_has_profile_photo,
            row.join_channel_title,
            row.social_profile_cache,
            row.social_analyzed_at,
            row.verify_challenge_secret,
        )
        assert row.bound_visitor_id == "fb_abc"
        if name == "recent":
            assert row.telegram_user_id == 7 and all(value is not None for value in personal)
        else:
            assert row.telegram_user_id == 0 and personal == (None,) * len(personal)
    runbook = _words((ROOT / "docs" / "DEPLOY.md").read_text(encoding="utf-8"))
    assert "only the fallback id" in runbook


async def test_the_stated_life_of_a_timing_pattern_is_the_real_one(
    api_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    # A pattern just short of 7 days survives a clean-up, so it lives until the next daily one.
    created = datetime.now(UTC) - timedelta(days=7) + timedelta(minutes=5)
    db_session.add(TypingPattern(telegram_user_id=1, channel_id=MEMBER_CHAT, created_at=created))
    await db_session.commit()
    await retention.purge_old_data(async_sessionmaker(db_session.bind, expire_on_commit=False))
    assert (await db_session.scalars(select(TypingPattern.id))).all()
    assert retention.RETENTION_INTERVAL_SECONDS == 24 * 60 * 60

    texts = await _notices(api_client)
    texts["README.md"] = _words((ROOT / "README.md").read_text(encoding="utf-8"))
    for name, text in texts.items():
        assert "about 8 days at most" in text, name
        assert "for 7 days at most" not in text, name


async def _tap_unban() -> tuple[MagicMock, MagicMock]:
    """The person appeals and an admin of the refusing chat taps Unban."""
    async with db.SessionLocal() as session:
        ban_id = await session.scalar(
            select(Ban.id).where(Ban.telegram_user_id == USER, Ban.channel_id == CHAT)
        )
        appeal = await create_appeal(session, telegram_user_id=USER, reason="x", ban_id=ban_id)
    app = MagicMock()
    app.bot = AsyncMock()
    app.bot.get_chat.return_value = SimpleNamespace(title="Harbor", username=None)
    query = MagicMock()
    query.data = f"apl_ok_{CHAT}_{appeal.id}"
    query.answer = AsyncMock()
    query.from_user = SimpleNamespace(
        id=ADMIN, username=None, first_name="Ada", last_name=None, full_name="Ada"
    )
    query.message.text = "card"
    query.message.reply_text = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=SimpleNamespace(status="administrator")
    )
    await appeals.on_appeal_callback(
        SimpleNamespace(callback_query=query), SimpleNamespace(application=app, bot=app.bot)
    )
    return app, query


@pytest.mark.parametrize(
    ("banned_in", "protected", "who"),
    [
        (0, [], "the person who runs this bot"),
        (TRUSTED, [TRUSTED], "the admins of the community that made it"),
        # A trusted chat that left the bot has no admin who can still lift it.
        (TRUSTED, [], "the person who runs this bot"),
    ],
)
async def test_unban_says_when_another_ban_still_refuses_the_person(
    app_db, monkeypatch: pytest.MonkeyPatch, banned_in: int, protected: list[int], who: str
) -> None:
    monkeypatch.setenv("TRUSTED_CHANNEL_IDS", str(TRUSTED))
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)
    monkeypatch.setattr(appeals, "get_registered_channel_ids", AsyncMock(return_value=protected))
    await _ban(VILLAIN, VILLAIN_TOKEN, chat=banned_in)
    assert (await _join(OWN_TOKEN)).decision == Decision.BLOCK
    await _ban(USER, OWN_TOKEN)  # the record this chat keeps of the refusal

    app, query = await _tap_unban()

    assert (await _join(OWN_TOKEN)).decision == Decision.BLOCK
    card = query.edit_message_text.await_args.args[0]
    [reply] = [call.args[0] for call in query.message.reply_text.await_args_list]
    told = app.bot.send_message.await_args.kwargs["text"]
    for text in (card, reply, told):
        assert "still applies" in text
        assert who in text
        assert "record" in text and "removed" in text
        assert "Ask to join again" not in text


@pytest.mark.parametrize(
    ("preset", "weak", "decision"),
    [
        # R3b: a member has the fingerprint.
        ("balanced", False, Decision.PENDING),
        ("open", False, Decision.PENDING),
        ("strict", False, Decision.BLOCK),
        # The fallback id that many people share never denies on its own.
        ("balanced", True, Decision.PENDING),
        ("strict", True, Decision.PENDING),
    ],
)
async def test_unban_says_refused_only_when_the_other_ban_still_denies(
    app_db, monkeypatch: pytest.MonkeyPatch, preset: str, weak: bool, decision: Decision
) -> None:
    monkeypatch.setattr(get_settings(), "channel_id", CHAT)
    monkeypatch.setattr(appeals, "get_registered_channel_ids", AsyncMock(return_value=[]))
    visitor = "fb_shared"
    fingerprint = hash_fingerprint(visitor) if weak else FP
    async with db.SessionLocal() as session:
        await upsert_channel_security_settings(
            session,
            channel_id=CHAT,
            preset=preset,
            evasion_mode="high_only",
            admin_ops_chat_id=None,
            network_registry_mode="off",
        )
        if weak:
            session.add(
                VerificationToken(
                    token="t",
                    telegram_user_id=USER,
                    channel_id=CHAT,
                    expires_at=datetime.now(UTC),
                    bound_visitor_id=visitor,
                )
            )
        else:
            session.add(
                Profile(
                    telegram_user_id=4242,
                    channel_id=CHAT,
                    fingerprint_hash=fingerprint,
                    keystroke_profile={},
                    device_type="mobile",
                    status="approved",
                )
            )
        await session.commit()
    await _ban(VILLAIN, VILLAIN_TOKEN, chat=0, fingerprint=fingerprint)
    await _ban(USER, OWN_TOKEN, fingerprint=fingerprint)  # this chat's Deny & Ban

    app, query = await _tap_unban()

    async with db.SessionLocal() as session:
        result = await check_known_bad(
            session,
            _chain(),
            telegram_user_id=USER,
            fingerprint_hash=fingerprint,
            ip_hash=IP,
            device_token_hash=OWN_TOKEN,
            channel_id=CHAT,
            fingerprint_weak=weak,
        )
    assert result.decision == decision
    card = query.edit_message_text.await_args.args[0]
    told = app.bot.send_message.await_args.kwargs["text"]
    replies = [call.args[0] for call in query.message.reply_text.await_args_list]
    if decision == Decision.BLOCK:
        assert "still applies" in card and "would be refused" in told and replies
    else:
        assert "Ask to join again" in told
        assert not any("still applies" in text or "refused" in text for text in (card, told))
        assert not replies
