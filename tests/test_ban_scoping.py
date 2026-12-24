"""Bans per community, linked-account alerts, bans learned from Telegram, restarts."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from telegram import (
    Chat,
    ChatMemberBanned,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    Update,
    User,
)
from telegram.error import BadRequest

from singulr.config import get_settings
from singulr.db import Base
from singulr.models import Ban, IPSession, Profile
from singulr.services.bans import record_ban
from singulr.services.channel_policy import EffectivePolicy
from singulr.services.matching import Decision, check_known_bad
from singulr.services.reinstatement import local_unban
from tests.verify_helpers import drain_alerts

CHANNEL_A = -100111
CHANNEL_B = -100222
OPS_CHAT = -100333
ADMIN = 1
BOT_ID = 999
BANNED = 5000
OTHER = 6000

FP = "0x" + "a1" * 32
OTHER_FP = "0x" + "b2" * 32
TOKEN = "0x" + "c3" * 32
OTHER_TOKEN = "0x" + "d4" * 32
IP = "0x" + "e5" * 32
OTHER_IP = "0x" + "f6" * 32


class _SessionContext:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def __aenter__(self) -> AsyncSession:
        return self.session

    async def __aexit__(self, *_exc: object) -> bool:
        return False


@pytest.fixture
def use_db(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
    """Point the bot's sessions at the test database and fix the chat settings."""
    for name, value in (
        ("CHANNEL_ID", str(CHANNEL_A)),
        ("ADMIN_OPS_CHAT_ID", str(OPS_CHAT)),
        ("LOG_CHANNEL_ID", "0"),
        ("TRUSTED_CHANNEL_IDS", ""),
    ):
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    monkeypatch.setattr("singulr.db.SessionLocal", lambda: _SessionContext(db_session))
    monkeypatch.setattr("singulr.bot.handlers.SessionLocal", lambda: _SessionContext(db_session))
    yield db_session
    get_settings.cache_clear()


def _profile(user_id: int, **overrides: object) -> Profile:
    values: dict[str, object] = {
        "telegram_user_id": user_id,
        "channel_id": CHANNEL_A,
        "fingerprint_hash": FP,
        "device_token_hash": TOKEN,
        "ip_hash": IP,
        "keystroke_profile": {},
        "device_type": "desktop",
        "status": "approved",
    }
    values.update(overrides)
    return Profile(**values)


async def _add(session: AsyncSession, *rows: object) -> None:
    session.add_all(rows)
    await session.commit()


def _policy(channel_id: int) -> EffectivePolicy:
    return EffectivePolicy(
        channel_id=channel_id,
        security_preset="balanced",
        ban_evasion_auto_deny_threshold=0.92,
        local_similarity_flag_threshold=0.85,
        network_registry_mode="read",
        share_bans_to_network=False,
        network_auto_reject_categories=[],
        instant_ban_categories=[],
        social_profiling_enabled=False,
        social_api_fail_mode="fail_open",
        social_pending_score_threshold=40,
        social_external_api_enabled=False,
        admin_ops_chat_id=None,
        automation_flag_mode="flag",
        ai_pending_score_threshold=50,
    )


def _chain() -> MagicMock:
    chain = MagicMock()
    chain.is_banned = AsyncMock(return_value=False)
    chain.get_reputation = AsyncMock(return_value={"score": 0, "active_bans": 0})
    chain.get_ban_history = AsyncMock(return_value=[])
    chain.overturn_ban = AsyncMock(return_value=None)
    return chain


async def _check(session: AsyncSession, channel_id: int, **overrides: object):
    values: dict[str, object] = {
        "telegram_user_id": OTHER,
        "fingerprint_hash": OTHER_FP,
        "device_token_hash": OTHER_TOKEN,
        "ip_hash": OTHER_IP,
        "channel_id": channel_id,
        "policy": _policy(channel_id),
    }
    values.update(overrides)
    return await check_known_bad(session, _chain(), **values)  # type: ignore[arg-type]


async def _bans(session: AsyncSession, *where: object) -> list[Ban]:
    return list((await session.scalars(select(Ban).where(*where).order_by(Ban.id))).all())


async def _ban_in_both(session: AsyncSession) -> None:
    await _add(session, _profile(BANNED), _profile(BANNED, channel_id=CHANNEL_B))
    await record_ban(session, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    await record_ban(session, telegram_user_id=BANNED, channel_id=CHANNEL_B)


# --- 1: one ban record per community ----------------------------------------


@pytest.mark.parametrize("channel_id", [CHANNEL_A, CHANNEL_B])
@pytest.mark.parametrize(
    "joiner",
    [{"telegram_user_id": BANNED}, {"device_token_hash": TOKEN}],
    ids=["account", "device"],
)
async def test_second_community_ban_is_stored_and_denies(
    db_session: AsyncSession, channel_id: int, joiner: dict
) -> None:
    await _ban_in_both(db_session)
    result = await _check(db_session, channel_id, **joiner)
    assert result.decision == Decision.BLOCK


async def test_overturning_one_community_leaves_the_other(db_session: AsyncSession) -> None:
    await _ban_in_both(db_session)
    [ban_a] = await _bans(db_session, Ban.channel_id == CHANNEL_A)

    await local_unban(db_session, _chain(), ban_id=ban_a.id)

    [ban_b] = await _bans(db_session, Ban.channel_id == CHANNEL_B)
    assert ban_b.status == "active"
    assert (await _check(db_session, CHANNEL_B, telegram_user_id=BANNED)).decision == Decision.BLOCK
    assert (await _check(db_session, CHANNEL_A, telegram_user_id=BANNED)).decision != Decision.BLOCK


async def test_operator_unban_by_account_overturns_every_community(
    db_session: AsyncSession,
) -> None:
    await _ban_in_both(db_session)
    assert await local_unban(db_session, _chain(), telegram_user_id=BANNED) is not None
    assert {ban.status for ban in await _bans(db_session)} == {"overturned"}


async def test_r3_uses_the_own_row_whose_ip_matches(db_session: AsyncSession) -> None:
    """A community ban and an operator ban share a fingerprint; only one has the IP."""
    await _add(
        db_session,
        Ban(telegram_user_id=1, channel_id=CHANNEL_A, fingerprint_hash=FP, ip_hash=OTHER_IP),
        Ban(telegram_user_id=2, channel_id=0, fingerprint_hash=FP, ip_hash=IP),
    )
    result = await _check(db_session, CHANNEL_A, fingerprint_hash=FP, ip_hash=IP)
    assert result.decision == Decision.BLOCK


async def test_old_unique_index_is_migrated() -> None:
    from singulr.db import _apply_schema_patches

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # The schema as it was: one row per fingerprint in the whole deployment.
            await conn.execute(text("DROP INDEX IF EXISTS uq_bans_fingerprint_channel_user"))
            await conn.execute(text("DROP INDEX ix_bans_fingerprint_hash"))
            await conn.execute(
                text("CREATE UNIQUE INDEX ix_bans_fingerprint_hash ON bans(fingerprint_hash)")
            )
            await _apply_schema_patches(conn)
            await _apply_schema_patches(conn)
            rows = (await conn.execute(text("PRAGMA index_list(bans)"))).fetchall()
            unique = {row[1]: row[2] for row in rows}
        assert unique["ix_bans_fingerprint_hash"] == 0
        assert unique["uq_bans_fingerprint_channel_user"] == 1
        async with AsyncSession(engine) as session:
            await _add(
                session,
                Ban(channel_id=CHANNEL_A, fingerprint_hash=FP),
                Ban(channel_id=CHANNEL_B, fingerprint_hash=FP),
            )
            assert len(await _bans(session)) == 2
    finally:
        await engine.dispose()


# --- 2: a ban covers one account --------------------------------------------


async def test_shared_fingerprint_does_not_merge_identities(db_session: AsyncSession) -> None:
    from singulr.services.identity import resolve_identity

    await _add(
        db_session, _profile(BANNED), _profile(OTHER, device_token_hash=OTHER_TOKEN)
    )
    first = await resolve_identity(
        db_session, telegram_user_id=BANNED, fingerprint_hash=FP, device_token_hash=TOKEN
    )
    second = await resolve_identity(
        db_session, telegram_user_id=OTHER, fingerprint_hash=FP, device_token_hash=OTHER_TOKEN
    )
    assert first != second


async def test_ban_does_not_ban_other_accounts(db_session: AsyncSession) -> None:
    """Even an account on the same identity (same browser) is only listed, not banned."""
    await _add(
        db_session,
        _profile(BANNED, identity_id="same"),
        _profile(OTHER, identity_id="same"),
    )
    await record_ban(db_session, telegram_user_id=BANNED, channel_id=CHANNEL_A)

    assert {ban.telegram_user_id for ban in await _bans(db_session)} == {BANNED}
    member = await db_session.scalar(select(Profile).where(Profile.telegram_user_id == OTHER))
    assert member.status == "approved"


async def test_second_ban_of_a_look_alike_keeps_its_own_device(db_session: AsyncSession) -> None:
    await _add(
        db_session,
        _profile(BANNED),
        _profile(OTHER, device_token_hash=OTHER_TOKEN, ip_hash=OTHER_IP, username_snapshot="o"),
    )
    await record_ban(db_session, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    await record_ban(db_session, telegram_user_id=OTHER, channel_id=CHANNEL_A)

    result = await _check(
        db_session, CHANNEL_A, telegram_user_id=7000, device_token_hash=OTHER_TOKEN
    )
    assert result.decision == Decision.BLOCK
    [first] = await _bans(db_session, Ban.telegram_user_id == BANNED)
    assert first.username_snapshot is None


async def test_ban_prompt_counts_the_accounts_own_profiles(use_db: AsyncSession) -> None:
    from singulr.bot.handlers import on_callback

    await _add(
        use_db,
        _profile(BANNED, identity_id="same"),
        _profile(OTHER, identity_id="same"),
    )
    update, context = _callback(f"ban_{CHANNEL_A}_{BANNED}")
    await on_callback(update, context)
    assert "1 stored device fingerprint" in update.callback_query.message.reply_text.await_args[0][0]


# --- 3: linked accounts are listed for the admins ---------------------------


def _app() -> MagicMock:
    app = MagicMock()
    for name in (
        "send_message",
        "ban_chat_member",
        "decline_chat_join_request",
        "get_chat_member",
        "get_chat",
    ):
        setattr(app.bot, name, AsyncMock())
    return app


def _callback(data: str) -> tuple[MagicMock, MagicMock]:
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.from_user.id = ADMIN
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="administrator")
    )
    query.message.reply_text = AsyncMock()
    update = MagicMock()
    update.callback_query = query
    context = MagicMock()
    context.application = _app()
    context.user_data = {}
    return update, context


def _linked_messages(app: MagicMock) -> list:
    return [
        call
        for call in app.bot.send_message.await_args_list
        if call.kwargs.get("chat_id") == OPS_CHAT and "Linked" in call.kwargs.get("text", "")
    ]


def _buttons(call) -> list[str]:
    return [b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]


async def _engine_deny(app: MagicMock) -> None:
    from singulr.bot.handlers import apply_verification_decision

    await apply_verification_decision(
        app, decision="block", telegram_user_id=BANNED, channel_id=CHANNEL_A
    )


@pytest.mark.parametrize(
    "shared",
    [
        {"fingerprint_hash": OTHER_FP, "device_token_hash": TOKEN, "ip_hash": OTHER_IP},
        {"fingerprint_hash": FP, "device_token_hash": OTHER_TOKEN, "ip_hash": IP},
    ],
    ids=["token", "fingerprint_and_ip"],
)
async def test_linked_account_is_listed_with_a_ban_button(
    use_db: AsyncSession, shared: dict
) -> None:
    await _add(use_db, _profile(BANNED), _profile(OTHER, **shared))
    await record_ban(use_db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _app()

    await _engine_deny(app)

    await drain_alerts()
    [message] = _linked_messages(app)
    assert str(OTHER) in message.kwargs["text"]
    assert _buttons(message) == [f"ban_{CHANNEL_A}_{OTHER}"]
    assert message.kwargs.get("parse_mode") is None


@pytest.mark.parametrize(
    "other",
    [
        {"device_token_hash": OTHER_TOKEN, "ip_hash": OTHER_IP},
        {"status": "held"},
        {"channel_id": CHANNEL_B},
        None,
    ],
    ids=["fingerprint_only", "not_admitted", "another_community", "nobody"],
)
async def test_no_message_without_linked_accounts(
    use_db: AsyncSession, other: dict | None
) -> None:
    await _add(use_db, _profile(BANNED))
    if other is not None:
        await _add(use_db, _profile(OTHER, **other))
    await record_ban(use_db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _app()

    await _engine_deny(app)

    await drain_alerts()
    assert _linked_messages(app) == []


async def test_linked_list_is_capped_at_ten(use_db: AsyncSession) -> None:
    await _add(use_db, _profile(BANNED), *[_profile(OTHER + i) for i in range(13)])
    await record_ban(use_db, telegram_user_id=BANNED, channel_id=CHANNEL_A)
    app = _app()

    await _engine_deny(app)

    await drain_alerts()
    [message] = _linked_messages(app)
    assert len(_buttons(message)) == 10
    assert "and 3 more" in message.kwargs["text"]


@pytest.mark.parametrize(
    "data", [f"deny_{CHANNEL_A}_{BANNED}", f"ban_sev_high_0_{CHANNEL_A}_{BANNED}"]
)
async def test_admin_bans_list_linked_accounts(use_db: AsyncSession, data: str) -> None:
    from singulr.bot.handlers import on_callback

    await _add(use_db, _profile(BANNED), _profile(OTHER))
    update, context = _callback(data)

    await on_callback(update, context)

    await drain_alerts()
    assert len(_linked_messages(context.application)) == 1


# --- 4: bans made in Telegram -----------------------------------------------


def _member_update(old: type, new: type, *, actor: int = ADMIN, chat: int = CHANNEL_A) -> Update:
    user = User(id=BANNED, first_name="Target", is_bot=False)

    def state(kind: type):
        if kind is ChatMemberBanned:
            return ChatMemberBanned(user=user, until_date=datetime.fromtimestamp(0, UTC))
        return kind(user=user)

    change = ChatMemberUpdated(
        chat=Chat(id=chat, type=Chat.SUPERGROUP),
        from_user=User(id=actor, first_name="Actor", is_bot=actor == BOT_ID),
        date=datetime.now(UTC),
        old_chat_member=state(old),
        new_chat_member=state(new),
    )
    return Update(update_id=1, chat_member=change)


def _bot_context() -> MagicMock:
    context = MagicMock()
    context.application = _app()
    context.bot.id = BOT_ID
    return context


async def test_telegram_ban_is_recorded_with_stored_evidence(use_db: AsyncSession) -> None:
    from singulr.bot.handlers import on_chat_member

    await _add(use_db, _profile(BANNED), _profile(OTHER))
    context = _bot_context()

    await on_chat_member(_member_update(ChatMemberMember, ChatMemberBanned), context)

    [ban] = await _bans(use_db)
    await drain_alerts()
    assert (ban.telegram_user_id, ban.channel_id, ban.category) == (BANNED, CHANNEL_A, "other")
    assert (ban.fingerprint_hash, ban.device_token_hash, ban.ip_hash) == (FP, TOKEN, IP)
    assert "Telegram" in ban.reason
    assert len(_linked_messages(context.application)) == 1


async def test_telegram_ban_without_profile_uses_the_session(use_db: AsyncSession) -> None:
    from singulr.bot.handlers import on_chat_member

    await _add(
        use_db,
        IPSession(
            ip_hash=IP,
            telegram_user_id=BANNED,
            channel_id=CHANNEL_A,
            action="opened",
            fingerprint_hash=FP,
        ),
    )
    await on_chat_member(_member_update(ChatMemberLeft, ChatMemberBanned), _bot_context())

    [ban] = await _bans(use_db)
    assert (ban.fingerprint_hash, ban.ip_hash) == (FP, IP)


@pytest.mark.parametrize(
    "kwargs",
    [{"actor": BOT_ID}, {"chat": -100444}],
    ids=["made_by_this_bot", "unprotected_chat"],
)
async def test_telegram_ban_is_ignored(use_db: AsyncSession, kwargs: dict) -> None:
    from singulr.bot.handlers import on_chat_member

    await on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned, **kwargs), _bot_context()
    )
    assert await _bans(use_db) == []


async def test_telegram_unban_overturns_this_community_only(use_db: AsyncSession) -> None:
    from singulr.bot.handlers import on_chat_member

    await _add(use_db, _profile(BANNED, device_type="mobile", fingerprint_hash=OTHER_FP))
    await _ban_in_both(use_db)

    await on_chat_member(_member_update(ChatMemberBanned, ChatMemberLeft), _bot_context())

    assert {b.status for b in await _bans(use_db, Ban.channel_id == CHANNEL_A)} == {"overturned"}
    assert {b.status for b in await _bans(use_db, Ban.channel_id == CHANNEL_B)} == {"active"}
    rows = (await use_db.execute(select(Profile.channel_id, Profile.status))).all()
    # Out of this community; the other community's ban and row are untouched.
    assert set(rows) == {(CHANNEL_A, "left"), (CHANNEL_B, "banned")}


def test_chat_member_handler_is_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    from telegram.ext import ChatMemberHandler

    from singulr.bot.handlers import build_bot_application, on_chat_member

    monkeypatch.setenv("BOT_TOKEN", "123456:TEST-token")
    get_settings.cache_clear()
    try:
        app = build_bot_application()
        [handler] = [
            h
            for h in app.handlers[0]
            if isinstance(h, ChatMemberHandler) and h.callback is on_chat_member
        ]
        assert handler.chat_member_types == ChatMemberHandler.CHAT_MEMBER
    finally:
        get_settings.cache_clear()


# --- 5: queued updates survive a restart ------------------------------------


async def test_polling_keeps_queued_updates_and_asks_for_chat_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from singulr import main

    bot_app = MagicMock()
    for name in ("initialize", "start", "stop", "shutdown"):
        setattr(bot_app, name, AsyncMock())
    bot_app.updater.start_polling = AsyncMock()
    bot_app.updater.stop = AsyncMock()
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "load_chat_roles_into_settings", AsyncMock())
    monkeypatch.setattr(main, "build_bot_application", lambda: bot_app)
    monkeypatch.setattr(main, "set_application", MagicMock())
    monkeypatch.setattr(main, "get_settings", lambda: MagicMock(bot_configured=True))

    async with main.lifespan(main.app):
        pass

    kwargs = bot_app.updater.start_polling.await_args.kwargs
    assert kwargs["drop_pending_updates"] is False
    assert sorted(kwargs["allowed_updates"]) == sorted(
        [
            "message",
            "edited_message",
            "channel_post",
            "edited_channel_post",
            "callback_query",
            "my_chat_member",
            "chat_member",
            "chat_join_request",
        ]
    )


def _stale_query(data: str) -> tuple[MagicMock, MagicMock]:
    update, context = _callback(data)
    update.callback_query.answer = AsyncMock(
        side_effect=BadRequest("Query is too old and response timeout expired or query id is invalid")
    )
    return update, context


async def test_stale_callback_still_runs_the_admin_action(use_db: AsyncSession) -> None:
    from singulr.bot.handlers import on_callback

    update, context = _stale_query(f"ban_{CHANNEL_A}_{BANNED}")
    await on_callback(update, context)
    update.callback_query.message.reply_text.assert_awaited_once()


@pytest.mark.parametrize(
    ("module", "name", "data"),
    [
        ("singulr.bot.handlers", "on_verify_channel_callback", "verifych_x"),
        ("singulr.bot.chat_setup", "on_chat_setup_callback", "chatsetup_skip_x"),
        ("singulr.bot.chat_setup", "on_chat_attach_callback", "chatattach_x"),
        ("singulr.bot.chat_setup", "on_setup_remove_callback", "setup_rm_x"),
        ("singulr.bot.tenant_reset", "on_reset_callback", "reset_x"),
        ("singulr.bot.security_wizard", "on_setup_policy_callback", "setup_px"),
        ("singulr.bot.security_wizard", "channel_pick_selected", "sec_chan_x"),
    ],
)
async def test_stale_callback_answer_does_not_raise(module: str, name: str, data: str) -> None:
    from importlib import import_module

    update, context = _stale_query(data)
    await getattr(import_module(module), name)(update, context)
    update.callback_query.answer.assert_awaited_once()


def test_every_callback_answer_is_best_effort() -> None:
    from pathlib import Path

    bot_dir = Path(__file__).resolve().parents[1] / "singulr" / "bot"
    bare = [
        path.name
        for path in bot_dir.glob("*.py")
        if path.name != "callbacks.py" and "query.answer(" in path.read_text(encoding="utf-8")
    ]
    assert bare == []


# --- 7: the weak fallback fingerprint ----------------------------------------


async def test_weak_fingerprint_is_not_used_outside_this_community(
    db_session: AsyncSession,
) -> None:
    await _add(
        db_session,
        *[
            IPSession(
                ip_hash=IP,
                telegram_user_id=4000 + index,
                channel_id=channel,
                action="block",
                fingerprint_hash=FP,
                shared=True,
                timestamp=datetime.now(UTC),
            )
            for index, channel in enumerate([CHANNEL_B, CHANNEL_B, -100444])
        ],
    )
    chain = _chain()
    chain.is_banned = AsyncMock(return_value=True)

    result = await check_known_bad(
        db_session,
        chain,
        telegram_user_id=OTHER,
        fingerprint_hash=FP,
        ip_hash=OTHER_IP,
        channel_id=CHANNEL_A,
        policy=_policy(CHANNEL_A),
        fingerprint_weak=True,
    )

    assert result.decision == Decision.APPROVE
    assert not any(f.startswith(("prior_blocks", "chain_", "network_")) for f in result.risk_factors)
    for lookup in (chain.is_banned, chain.get_reputation, chain.get_ban_history):
        lookup.assert_not_awaited()


@pytest.mark.parametrize(("visitor_id", "registered"), [("fb_abc", False), ("strong-id", True)])
async def test_weak_fingerprint_is_not_registered_on_chain(
    api_client, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    visitor_id: str, registered: bool,
) -> None:
    from singulr.services.tokens import create_token
    from tests.test_api_verify import _submit_body
    from tests.verify_helpers import challenge_proof_for

    register = AsyncMock()
    monkeypatch.setattr("singulr.api.verify._chain.register_fingerprint", register)
    monkeypatch.setattr("singulr.api.verify._notify_bot", AsyncMock(return_value="approve"))
    token = await create_token(db_session, telegram_user_id=333, channel_id=99)
    proof = await challenge_proof_for(api_client, token, visitor_id=visitor_id)

    response = await api_client.post(
        "/api/verify/submit",
        json=_submit_body(token, challenge_proof=proof) | {"visitor_id": visitor_id},
    )

    assert response.json()["decision"] == "approve"
    assert register.await_count == int(registered)


# --- 8: leftovers ------------------------------------------------------------


async def test_admin_deny_sends_the_dm_before_declining(use_db: AsyncSession) -> None:
    from singulr.bot.handlers import on_callback

    await _add(use_db, _profile(BANNED))
    update, context = _callback(f"deny_{CHANNEL_A}_{BANNED}")
    order: list[str] = []
    bot = context.application.bot
    bot.send_message.side_effect = lambda **kwargs: order.append(f"dm:{kwargs['chat_id']}")
    bot.decline_chat_join_request.side_effect = lambda **_: order.append("decline")

    await on_callback(update, context)

    assert order[:2] == [f"dm:{BANNED}", "decline"]


@pytest.mark.parametrize("status", ["approved", "reverification_required"])
async def test_rhythm_pool_counts_every_member_status(
    db_session: AsyncSession, status: str
) -> None:
    from tests.test_engine_rules import _check as engine_check
    from tests.test_engine_rules import _rhythm_world, _typing
    from tests.test_engine_rules import IP as ENGINE_IP

    banned, _ = await _rhythm_world(db_session)
    for profile in (await db_session.scalars(select(Profile))).all():
        if profile.status == "approved":
            profile.status = status
    await db_session.commit()

    result = await engine_check(db_session, ip_hash=ENGINE_IP, keystroke_profile=_typing(banned))

    assert "rhythm_ranks_linked_ban" in result.risk_factors
