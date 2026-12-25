"""An ordinary chat admin can install and use the bot without reading a document."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from telegram.error import BadRequest, Forbidden, TimedOut

from singulr.bot import chat_setup, handlers, security_wizard
from singulr.config import get_settings
from singulr.db import Base
from singulr.models import (
    Ban,
    ChannelSecuritySettings,
    ChatRole,
    Profile,
    StylometryProfile,
    VerificationToken,
)
from singulr.services import telegram_actions
from singulr.services.channel_policy import get_effective_channel_policy
from singulr.services.hashing import hash_fingerprint
from singulr.services.stylometry import (
    extract_features,
    merge_feature_vectors,
    stylometry_similarity,
)
from singulr.services.watcher import find_watcher_matches
from tests.verify_helpers import drain_alerts

CHANNEL = -1001111
OPS = -1002222
LOG = -1003333
INSTALLER = 777
JOINER = 5555


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch: pytest.MonkeyPatch):
    for name in ("CHANNEL_ID", "ADMIN_OPS_CHAT_ID", "LOG_CHANNEL_ID", "SOCIAL_API_URL",
                 "SOCIAL_BLOCKLIST_PATH", "TRUSTED_CHANNEL_IDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "singulr.config.Settings.model_config", {"env_file": None, "extra": "ignore"}
    )
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def factory(monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    for module in (
        "singulr.db",
        "singulr.bot.chat_setup",
        "singulr.bot.handlers",
        "singulr.bot.security_wizard",
    ):
        monkeypatch.setattr(f"{module}.SessionLocal", sessions)
    yield sessions
    await engine.dispose()


async def _add(factory, *rows) -> None:
    async with factory() as session:
        session.add_all(rows)
        await session.commit()


def _role(chat_id: int, role: str, *, attached: int | None = None, title: str = "Harbor") -> ChatRole:
    return ChatRole(
        chat_id=chat_id,
        role=role,
        title=title,
        chat_type="supergroup",
        assigned_by=INSTALLER,
        attached_channel_id=attached,
    )


def _app(*, unreachable: tuple[int, ...] = ()) -> MagicMock:
    app = MagicMock()

    async def _send(**kwargs):
        if kwargs["chat_id"] in unreachable:
            raise Forbidden("bot can't initiate conversation")
        return MagicMock()

    app.bot.send_message = AsyncMock(side_effect=_send)
    return app


def _sent(app: MagicMock) -> list[tuple[int, str]]:
    return [(c.kwargs["chat_id"], c.kwargs["text"]) for c in app.bot.send_message.await_args_list]


def _buttons(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def _admin_bot(**chat) -> MagicMock:
    bot = MagicMock()
    bot.create_chat_invite_link = AsyncMock(
        return_value=SimpleNamespace(invite_link="https://t.me/+abc123")
    )
    bot.get_chat = AsyncMock(
        return_value=SimpleNamespace(
            type=chat.get("type", "supergroup"),
            username=chat.get("username"),
            join_by_request=chat.get("join_by_request"),
        )
    )
    bot.get_me = AsyncMock(return_value=SimpleNamespace(id=999, username="singulr_bot"))
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="administrator"))
    bot.get_chat_administrators = AsyncMock(return_value=[])
    bot.send_message = AsyncMock()
    return bot


# --- item 1: the bot makes the invite link ---


@pytest.mark.asyncio
async def test_invite_link_is_made_with_join_approval() -> None:
    from singulr.bot.install_help import send_share_link

    bot, reply = _admin_bot(), AsyncMock()
    await send_share_link(bot, reply, CHANNEL, "Harbor")

    bot.create_chat_invite_link.assert_awaited_once_with(
        chat_id=CHANNEL, name="Singulr verified", creates_join_request=True
    )
    text = reply.await_args_list[0].args[0]
    assert "https://t.me/+abc123" in text
    assert "Share this link. Everyone who uses it is checked before they get in." in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [(BadRequest("Not enough rights"), "Invite Users via Link"), (TimedOut(), "Get invite link")],
)
async def test_invite_link_failure_says_what_to_do(error, expected) -> None:
    from singulr.bot.install_help import send_share_link

    bot, reply = _admin_bot(), AsyncMock()
    bot.create_chat_invite_link.side_effect = error
    await send_share_link(bot, reply, CHANNEL, "Harbor")

    text = reply.await_args.args[0]
    assert expected in text and "https://" not in text
    if isinstance(error, BadRequest):
        assert "Administrators" in text


@pytest.mark.asyncio
async def test_setup_menu_offers_and_sends_the_invite_link(factory) -> None:
    rows = [_role(CHANNEL, "channel")]
    await _add(factory, *rows)
    _, keyboard = await chat_setup.format_setup_status(rows)
    assert f"setup_link_{CHANNEL}" in _buttons(keyboard)

    update = MagicMock()
    query = update.callback_query
    query.data = f"setup_link_{CHANNEL}"
    query.answer = AsyncMock()
    query.from_user.id = INSTALLER
    query.message.chat.type = "private"
    query.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot = _admin_bot()
    await chat_setup.on_setup_link_callback(update, context)
    assert "https://t.me/+abc123" in query.message.reply_text.await_args_list[0].args[0]

    context.bot = _admin_bot()
    context.bot.get_chat_member.return_value = SimpleNamespace(status="member")
    await chat_setup.on_setup_link_callback(update, context)
    context.bot.create_chat_invite_link.assert_not_awaited()


def _confirm_update() -> tuple[MagicMock, MagicMock]:
    update = MagicMock()
    query = update.callback_query
    query.data = "sec_confirm_yes"
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot = _admin_bot(username="harbor")
    context.user_data = {
        security_wizard.WIZARD_CHANNEL_KEY: CHANNEL,
        security_wizard.WIZARD_PRESET_KEY: "balanced",
        security_wizard.WIZARD_NETWORK_MODE_KEY: "read_write",
    }
    return update, context


@pytest.mark.asyncio
async def test_security_on_a_registered_chat_sends_no_second_link(factory, monkeypatch) -> None:
    """The link was given when the chat was protected."""
    monkeypatch.setattr(security_wizard, "is_channel_admin", AsyncMock(return_value=True))
    await _add(factory, _role(CHANNEL, "channel"))

    update, context = _confirm_update()
    await security_wizard.confirm_selected(update, context)

    context.bot.create_chat_invite_link.assert_not_awaited()
    update.callback_query.message.reply_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_finishing_setup_sends_link_and_warning_once(factory, monkeypatch) -> None:
    """A chat set only in the settings was never tapped, so it has no link yet."""
    monkeypatch.setattr(security_wizard, "is_channel_admin", AsyncMock(return_value=True))

    update, context = _confirm_update()
    await security_wizard.confirm_selected(update, context)
    replies = [c.args[0] for c in update.callback_query.message.reply_text.await_args_list]
    assert any("https://t.me/+abc123" in text for text in replies)
    assert any("@harbor" in text for text in replies)

    update, context = _confirm_update()
    await security_wizard.confirm_selected(update, context)
    update.callback_query.message.reply_text.assert_not_awaited()


# --- item 2: doors the bot cannot see ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat", "expected"),
    [
        ({"type": "supergroup", "username": "harbor"}, "Approve new members"),
        ({"type": "supergroup", "username": "harbor", "join_by_request": True}, None),
        ({"type": "channel", "username": "harbor"}, "public channel"),
        ({"type": "channel"}, None),
        ({"type": "supergroup"}, None),
    ],
)
async def test_public_chat_warning(chat, expected) -> None:
    from singulr.bot.install_help import door_warning

    text = await door_warning(_admin_bot(**chat), CHANNEL, "Harbor")
    if expected is None:
        assert text is None
    else:
        assert expected in text and "@harbor" in text


# --- item 3: rights in words ---


def test_missing_rights_name_the_switch() -> None:
    from singulr.bot.install_help import INVITE_RIGHT, missing_rights

    admin = SimpleNamespace(
        status="administrator", can_invite_users=False, can_restrict_members=False
    )
    assert missing_rights(admin, "supergroup") == [INVITE_RIGHT, "Ban Users"]
    assert len(missing_rights(admin, "channel")) == 1
    assert "Invite Users via Link" in missing_rights(admin, "channel")[0]
    plain = SimpleNamespace(status="member")
    assert missing_rights(plain, "supergroup") == [INVITE_RIGHT, "Ban Users"]
    full = SimpleNamespace(
        status="administrator", can_invite_users=True, can_restrict_members=True
    )
    assert missing_rights(full, "supergroup") == []
    assert missing_rights(SimpleNamespace(status="creator"), "supergroup") == []


def _rights_update(old: dict, new: dict, chat_type: str = "supergroup") -> MagicMock:
    update = MagicMock()
    cmu = update.my_chat_member
    cmu.chat = SimpleNamespace(id=CHANNEL, type=chat_type, title="Harbor")
    cmu.old_chat_member = SimpleNamespace(**old)
    cmu.new_chat_member = SimpleNamespace(**new)
    cmu.from_user.id = INSTALLER
    return update


FULL = {"status": "administrator", "can_invite_users": True, "can_restrict_members": True}
NO_BAN = {**FULL, "can_restrict_members": False}


@pytest.mark.asyncio
async def test_losing_a_right_tells_the_installer(factory) -> None:
    await _add(factory, _role(CHANNEL, "channel"))
    context = MagicMock()
    context.bot = _admin_bot()

    await chat_setup.on_my_chat_member(_rights_update(FULL, NO_BAN), context)

    call = context.bot.send_message.await_args
    assert call.kwargs["chat_id"] == INSTALLER
    assert "Ban Users" in call.kwargs["text"]
    assert "Invite Users via Link" not in call.kwargs["text"]

    context.bot.send_message.reset_mock()
    await chat_setup.on_my_chat_member(_rights_update(NO_BAN, NO_BAN), context)
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_adding_without_rights_says_so_in_the_first_message(factory) -> None:
    context = MagicMock()
    context.bot = _admin_bot()

    await chat_setup.on_my_chat_member(
        _rights_update({"status": "left"}, NO_BAN), context
    )

    context.bot.send_message.assert_awaited_once()
    assert "Ban Users" in context.bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_setup_command_reports_missing_right(factory) -> None:
    await _add(factory, _role(CHANNEL, "channel"))
    bot = _admin_bot()

    async def _member(chat_id, user_id):
        return SimpleNamespace(**(NO_BAN if user_id == 999 else {"status": "administrator"}))

    bot.get_chat_member = AsyncMock(side_effect=_member)
    update = MagicMock()
    update.effective_chat.type = "private"
    update.effective_user.id = INSTALLER
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot = bot

    await chat_setup.setup_command(update, context)

    assert "Ban Users" in update.message.reply_text.await_args.kwargs["text"]


# --- items 4 and 5: alerts reach a person ---


@pytest.mark.asyncio
async def test_attached_alerts_chat_used_without_the_wizard(factory, monkeypatch) -> None:
    monkeypatch.setenv("LOG_CHANNEL_ID", str(LOG))
    get_settings.cache_clear()
    await _add(factory, _role(CHANNEL, "channel"), _role(OPS, "ops", attached=CHANNEL))
    async with factory() as session:
        policy = await get_effective_channel_policy(session, CHANNEL)
    await drain_alerts()
    app = _app()

    await telegram_actions.log_to_ops_channel(
        app,
        "PENDING_REVIEW",
        channel_id=CHANNEL,
        admin_ops_chat_id=policy.admin_ops_chat_id,
        user_id=JOINER,
        reason="x",
    )

    await drain_alerts()
    assert [chat for chat, _ in _sent(app)] == [OPS]


@pytest.mark.asyncio
async def test_attached_alerts_chat_beats_a_stored_wizard_choice(factory) -> None:
    await _add(factory, _role(CHANNEL, "channel"), _role(OPS, "ops", attached=CHANNEL))
    assert await telegram_actions.resolve_admin_ops_chat_id(CHANNEL, override=LOG) == OPS


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["PENDING_REVIEW", "ADMIT_FAILED", "ELEVATED_RISK"])
async def test_no_alerts_chat_dms_the_installer(factory, event) -> None:
    await _add(factory, _role(CHANNEL, "channel"), _role(LOG, "log", attached=CHANNEL))
    app = _app()

    await telegram_actions.log_to_ops_channel(
        app, event, channel_id=CHANNEL, user_id=JOINER, reason="x", body="b"
    )

    await drain_alerts()
    assert [chat for chat, _ in _sent(app)] == [INSTALLER]
    assert "Harbor" in _sent(app)[0][1] and "no alerts chat" in _sent(app)[0][1]
    assert app.bot.send_message.await_args.kwargs["reply_markup"] is not None or event == "none"


@pytest.mark.asyncio
async def test_installer_unreachable_falls_back_to_log_chat(factory) -> None:
    await _add(factory, _role(CHANNEL, "channel"), _role(LOG, "log", attached=CHANNEL))
    app = _app(unreachable=(INSTALLER,))

    await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL, user_id=JOINER, reason="x"
    )

    await drain_alerts()
    assert [chat for chat, _ in _sent(app)] == [INSTALLER, LOG]


@pytest.mark.asyncio
async def test_broken_alerts_chat_falls_back_to_installer(factory) -> None:
    await _add(factory, _role(CHANNEL, "channel"), _role(OPS, "ops", attached=CHANNEL))
    app = _app(unreachable=(OPS,))

    await telegram_actions.log_to_ops_channel(
        app, "PENDING_REVIEW", channel_id=CHANNEL, user_id=JOINER, reason="x"
    )

    await drain_alerts()
    assert [chat for chat, _ in _sent(app)] == [OPS, INSTALLER]


@pytest.mark.asyncio
async def test_setup_summary_explains_missing_alerts_chat(factory) -> None:
    rows = [_role(CHANNEL, "channel")]
    await _add(factory, *rows)
    text, _ = await chat_setup.format_setup_status(rows)
    assert "Alerts: to you in private" in text
    assert "Log chat: none" in text
    assert "Level: Balanced. Send /security to change it." in text
    assert "waiting" not in text and "not set" not in text


async def test_one_chat_admin_gets_the_settings_buttons_after_security(factory) -> None:
    rows = [_role(CHANNEL, "channel")]
    await _add(
        factory,
        *rows,
        ChannelSecuritySettings(
            channel_id=CHANNEL,
            security_preset="strict",
            wizard_completed_at=datetime.now(UTC).replace(tzinfo=None),
        ),
    )
    _, markup = await chat_setup.format_setup_status(rows)
    data = [button.callback_data for row in markup.inline_keyboard for button in row]
    assert f"setup_pv_{CHANNEL}" in data
    assert f"setup_link_{CHANNEL}" in data


# --- item 6: the wizard says what happens ---


def test_wizard_has_at_most_five_steps_and_plain_words() -> None:
    assert security_wizard.WIZARD_TOTAL_QUESTIONS + 1 <= 5  # questions plus Confirm
    text = security_wizard._preset_question_text()
    for word in ("Open", "Balanced (recommended)", "Strict", "Held", "note"):
        assert word in text
    assert "fingerprint" not in text.lower() and "threshold" not in text.lower()
    assert "Flag only" not in security_wizard._automation_question_text()
    row = ChannelSecuritySettings(
        channel_id=CHANNEL,
        security_preset="balanced",
        network_registry_mode="read_write",
        share_bans_to_network=True,
        social_profiling_enabled=True,
        ban_evasion_auto_deny_threshold=0.92,
        local_similarity_flag_threshold=0.85,
        ai_pending_score_threshold=50,
    )
    summary = security_wizard.format_policy_summary(row)
    assert "threshold" not in summary.lower() and "0.9" not in summary and "50" not in summary


def _tap(data: str) -> MagicMock:
    update = MagicMock()
    query = update.callback_query
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message.reply_text = AsyncMock()
    return update


@pytest.mark.asyncio
async def test_wizard_path_and_strict_skips_automation(monkeypatch) -> None:
    monkeypatch.setattr(security_wizard, "is_channel_admin", AsyncMock(return_value=True))
    state = security_wizard.WizardState
    for preset, after_profiles in (("balanced", state.AUTOMATION), ("strict", state.CONFIRM)):
        context = MagicMock()
        context.user_data = {security_wizard.WIZARD_CHANNEL_KEY: CHANNEL}
        assert (
            await security_wizard.preset_selected(_tap(f"sec_preset_{preset}"), context)
            == state.NETWORK_MODE
        )
        assert (
            await security_wizard.network_mode_selected(_tap("sec_net_read"), context)
            == state.SOCIAL
        )
        assert await security_wizard.social_selected(_tap("sec_soc_done"), context) == after_profiles


def test_profile_types_shown_only_when_a_list_can_use_them(monkeypatch) -> None:
    keyboard = security_wizard._social_keyboard(
        profiling=True, external=False, instant={"impersonation"}
    )
    assert _buttons(keyboard) == ["sec_soc_toggle_prof", "sec_soc_done"]
    monkeypatch.setenv("SOCIAL_BLOCKLIST_PATH", "list.json")
    get_settings.cache_clear()
    keyboard = security_wizard._social_keyboard(
        profiling=True, external=False, instant={"impersonation"}
    )
    assert "sec_ib_scam_fraud" in _buttons(keyboard)


# --- item 7: a stranger learns nothing ---


def _start_update(user_id: int) -> tuple[MagicMock, MagicMock]:
    update = MagicMock()
    update.effective_user = SimpleNamespace(
        id=user_id, first_name="Sam", last_name=None, username=None, language_code=None
    )
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.bot = _admin_bot()
    return update, context


def _token(user_id: int, channel_id: int, *, age: timedelta = timedelta()) -> VerificationToken:
    now = datetime.now(UTC) - age
    return VerificationToken(
        token=f"t{user_id}{channel_id}{age.days}",
        telegram_user_id=user_id,
        channel_id=channel_id,
        created_at=now,
        expires_at=now + timedelta(minutes=10),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [None, timedelta(days=30)])
async def test_stranger_start_gets_a_neutral_message(factory, age) -> None:
    await _add(
        factory,
        _role(CHANNEL, "channel", title="Secret Club"),
        _role(CHANNEL - 1, "channel", title="Other Club"),
    )
    if age:
        await _add(factory, _token(JOINER, CHANNEL, age=age))
    update, context = _start_update(JOINER)

    await handlers.start_command(update, context)

    update.message.reply_text.assert_awaited_once()
    call = update.message.reply_text.await_args
    assert "Club" not in call.args[0] and "/help" in call.args[0]
    assert "reply_markup" not in call.kwargs
    context.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_offers_only_the_users_own_chat(factory) -> None:
    await _add(
        factory,
        _role(CHANNEL, "channel", title="Secret Club"),
        _role(CHANNEL - 1, "channel", title="Other Club"),
        _token(JOINER, CHANNEL),
    )
    update, context = _start_update(JOINER)

    await handlers.start_command(update, context)

    assert "/verify?token=" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_forged_channel_pick_is_refused(factory) -> None:
    await _add(factory, _role(CHANNEL, "channel"))
    update = _tap(f"verifych_{CHANNEL}")
    update.callback_query.from_user.id = JOINER

    await handlers.on_verify_channel_callback(update, MagicMock())

    assert "token=" not in update.callback_query.message.reply_text.await_args.args[0]


# --- item 8: a late join request ---


def _join(app: MagicMock) -> tuple[MagicMock, MagicMock]:
    update = MagicMock()
    request = update.chat_join_request
    request.chat = SimpleNamespace(id=CHANNEL, type="supergroup")
    request.from_user = SimpleNamespace(
        id=JOINER, first_name="Sam", last_name=None, username="sam", language_code="en"
    )
    app.bot.restrict_chat_member = AsyncMock()
    app.bot.get_chat = AsyncMock(return_value=SimpleNamespace(title="Harbor"))
    app.bot.get_user_profile_photos = AsyncMock(return_value=SimpleNamespace(total_count=1))
    return update, MagicMock(application=app)


@pytest.mark.asyncio
async def test_late_join_request_from_a_member_does_nothing(factory) -> None:
    app = _app()
    app.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    update, context = _join(app)

    await handlers.on_join_request(update, context)

    app.bot.restrict_chat_member.assert_not_awaited()
    app.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_refused_dm_alert_says_to_ask_again(factory) -> None:
    await _add(factory, _role(CHANNEL, "channel"), _role(OPS, "ops", attached=CHANNEL))
    app = _app(unreachable=(JOINER,))
    app.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="left"))
    update, context = _join(app)

    await handlers.on_join_request(update, context)

    await drain_alerts()
    assert "ask to join again" in _sent(app)[-1][1]


# --- item 9: only this community's history ---


@pytest.mark.asyncio
async def test_history_shows_own_bans_and_only_counts_others(factory) -> None:
    fingerprint = "0x" + "9" * 64
    await _add(
        factory,
        Ban(fingerprint_hash=fingerprint, channel_id=CHANNEL, reason="own reason"),
        Ban(
            fingerprint_hash=fingerprint,
            channel_id=-2,
            reason="their private note",
            category="spam",
            username_snapshot="theirname",
        ),
        Ban(fingerprint_hash=fingerprint, channel_id=-3, reason="r", category="scam_fraud"),
        Ban(
            fingerprint_hash=fingerprint,
            channel_id=-4,
            reason="hidden",
            category="nsfw",
            shared=False,
        ),
    )

    text = await handlers._ban_history_for_fingerprint(fingerprint, CHANNEL)

    assert "own reason" in text
    assert "Banned in 2 other communities: scam fraud, spam" in text
    for leak in ("their private note", "theirname", "-2", "-3", "nsfw", "hidden"):
        assert leak not in text.replace(datetime.now(UTC).date().isoformat(), "")


# --- item 10: the watcher ---

_SHORT = ["lol yeah", "nah idk", "whatever man", "yeah sure lol", "lol nah"]
_FORMAL = [
    "I would like to raise a concern about the schedule for next week.",
    "Could the organisers please confirm the venue before Friday afternoon?",
    "Thank you for the thorough explanation; it answered every question I had.",
]
_SHOUTY = ["BUY NOW!!! HUGE GAINS!!!", "DONT MISS OUT!!!", "LAST CHANCE!!! CLICK!!!"]
_EMOJI = ["\U0001F600\U0001F600 so fun \U0001F389", "love it \U0001F60D\U0001F60D", "\U0001F680 go"]


def _vector(messages: list[str]) -> dict[str, float]:
    return merge_feature_vectors([extract_features(m) for m in messages])


def test_raw_cosine_scores_unrelated_writers_as_near_identical() -> None:
    """Records why a score over the threshold alone is not evidence."""
    scores = [
        stylometry_similarity(_vector(a), _vector(b))
        for a, b in ((_SHORT, _FORMAL), (_SHORT, _SHOUTY), (_FORMAL, _EMOJI), (_SHOUTY, _EMOJI))
    ]
    assert min(scores) > get_settings().stylometry_similarity_threshold


def _style(user_id: int, text: str) -> StylometryProfile:
    return StylometryProfile(
        telegram_user_id=user_id, feature_vector=_vector([text]), message_count=6
    )


async def _watcher_world(factory, members: int) -> None:
    """A banned writer, one member who writes the same way, and others who do not."""
    await _add(
        factory,
        Ban(telegram_user_id=1, fingerprint_hash="0x" + "a" * 64, reason="r", channel_id=CHANNEL),
        _style(1, "x" * 20),
        _style(2, "x" * 20),
        # Far longer messages: each is less like the ban than member 2 is.
        *[_style(100 + n, "word " * (60 + n)) for n in range(members)],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("others", "expected"), [(5, []), (25, [2])])
async def test_style_alert_needs_the_nearest_of_twenty(factory, others, expected) -> None:
    await _watcher_world(factory, others)
    async with factory() as session:
        matches = await find_watcher_matches(session)
    assert [m["user_id"] for m in matches if m["user_id"] == 2] == expected


@pytest.mark.asyncio
async def test_watcher_alerts_once_per_member_and_ban(factory, monkeypatch) -> None:
    # A writer with no profile belongs to the configured primary chat, never a guessed one.
    monkeypatch.setenv("CHANNEL_ID", str(CHANNEL))
    get_settings.cache_clear()
    await _watcher_world(factory, 25)
    async def delivered(*_args, on_done, **_kwargs):
        await on_done(-100)

    alert = AsyncMock(side_effect=delivered)
    monkeypatch.setattr(handlers, "log_to_ops_channel", alert)
    context = MagicMock()

    await handlers.run_watcher_job(context)
    await drain_alerts()
    first = alert.await_count
    await handlers.run_watcher_job(context)

    await drain_alerts()
    assert first >= 1 and alert.await_count == first
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_watcher_does_not_borrow_a_style_through_a_shared_fingerprint(factory) -> None:
    await _watcher_world(factory, 25)
    fingerprint = "0x" + "a" * 64
    async with factory() as session:
        await session.delete(await session.get(StylometryProfile, 1))
        session.add(
            Profile(
                telegram_user_id=2,
                fingerprint_hash=fingerprint,
                keystroke_profile={},
                device_type="desktop",
            )
        )
        await session.commit()
        matches = await find_watcher_matches(session)
    assert matches == []


def _chain() -> MagicMock:
    chain = MagicMock()
    chain.reads_required = True
    chain.is_banned = AsyncMock(return_value=True)
    return chain


def _profile(user_id: int, fingerprint: str, **kwargs) -> Profile:
    return Profile(
        telegram_user_id=user_id,
        fingerprint_hash=fingerprint,
        keystroke_profile={},
        device_type="desktop",
        channel_id=CHANNEL,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_network_sweep_needs_more_than_a_fingerprint(factory) -> None:
    fingerprint = "0x" + "c" * 64
    await _add(
        factory,
        _profile(10, fingerprint, ip_hash="home"),
        _profile(11, fingerprint, ip_hash="elsewhere"),
        Ban(fingerprint_hash=fingerprint, channel_id=-9, ip_hash="home", reason="r"),
    )
    async with factory() as session:
        matches = await find_watcher_matches(session, chain=_chain())
    assert [m["user_id"] for m in matches] == [10]


@pytest.mark.asyncio
async def test_network_sweep_never_looks_up_a_fallback_id(factory) -> None:
    fingerprint = hash_fingerprint("fb_abc")
    token = _token(10, CHANNEL)
    token.bound_visitor_id = "fb_abc"
    await _add(factory, _profile(10, fingerprint), token)
    chain = _chain()
    async with factory() as session:
        await find_watcher_matches(session, chain=chain)
    chain.is_banned.assert_not_awaited()
