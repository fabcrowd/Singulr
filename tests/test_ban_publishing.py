"""Every ban reaches the admins with its reason, and nobody is banned without an earlier ban."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import ChatMemberBanned, ChatMemberLeft, ChatMemberMember

from singulr.bot import handlers, runtime
from singulr.bot.ban_flow import severity_keyboard
from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory
from singulr.models import ChatRole
from singulr.services import telegram_actions
from tests import test_review_findings
from tests.test_ban_scoping import (
    BANNED,
    CHANNEL_A,
    CHANNEL_B,
    OPS_CHAT,
    _add,
    _bans,
    _member_update,
    _profile,
)
from tests.test_review_findings import (
    ADMIN_A,
    ADMIN_B,
    _app,
    _channel,
    _query,
    _sent,
)
from tests.verify_helpers import drain_alerts

db = test_review_findings.db

LOG = -100444
SECOND_ADMIN = 333
# The severity step carries the category as its number.
SEVERITY = next(
    button.callback_data.rsplit("_", 2)[0]
    for row in severity_keyboard(BanCategory.SPAM, 1, 2).inline_keyboard
    for button in row
    if "high" in button.text.lower()
)


@pytest.fixture(autouse=True)
def _fresh_limits():
    telegram_actions.reset_private_alert_limits()
    yield
    telegram_actions.reset_private_alert_limits()


def _bot(channel: int, admin: int) -> MagicMock:
    statuses = {(channel, admin): "administrator", (channel, SECOND_ADMIN): "administrator"}
    app = _app(statuses)
    app.job_queue = None
    return app


async def _primary(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The primary chat, with an alerts group and a log chat."""
    monkeypatch.setenv("LOG_CHANNEL_ID", str(LOG))
    get_settings.cache_clear()
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED, status="held"))
    return _bot(CHANNEL_A, ADMIN_A)


async def _no_alerts_chat(db: AsyncSession, *, log: bool = True) -> MagicMock:
    """A second community: an installer, maybe a log chat, no alerts chat."""
    rows = [_channel(CHANNEL_B, ADMIN_B), _profile(BANNED, status="held", channel_id=CHANNEL_B)]
    if log:
        rows.append(ChatRole(chat_id=LOG, role="log", attached_channel_id=CHANNEL_B))
    await _add(db, *rows)
    return _bot(CHANNEL_B, ADMIN_B)


async def _tap(data: str, admin: int, app: MagicMock) -> None:
    update, context = _query(data, admin, app)
    who = update.callback_query.from_user
    who.first_name, who.last_name, who.username = "Ada", None, "ada"
    await handlers.on_callback(update, context)
    await drain_alerts()


async def _telegram_ban(app: MagicMock, *, chat: int = CHANNEL_A) -> None:
    context = MagicMock()
    context.application = app
    context.bot = app.bot
    await handlers.on_chat_member(
        _member_update(ChatMemberMember, ChatMemberBanned, chat=chat), context
    )
    await drain_alerts()


def _records(app: MagicMock, chat: int) -> list[str]:
    return [text for to, text in _sent(app) if to == chat and "Banned by" in text]


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ("deny", "They denied the verification request. Category: other."),
        (SEVERITY, "Category: spam (high)."),
    ],
)
async def test_a_button_ban_is_published_once_with_its_reason(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, data: str, reason: str
) -> None:
    app = await _primary(db, monkeypatch)

    await _tap(f"{data}_{CHANNEL_A}_{BANNED}", ADMIN_A, app)

    [card] = _records(app, OPS_CHAT)
    assert card.startswith("🚫 Banned by Ada (@ada): ") and card.endswith(reason)
    assert f"user ID {BANNED}" in card
    assert _records(app, LOG) == [card]
    assert _records(app, ADMIN_A) == []


async def test_a_telegram_ban_is_published_and_names_the_admin(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _primary(db, monkeypatch)

    await _telegram_ban(app)

    [card] = _records(app, OPS_CHAT)
    assert "Banned by Actor in Telegram" in card
    assert "An admin banned or removed them in Telegram." in card
    assert _records(app, LOG) == [card]


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ("raid_in_chat", "Reason: raid in chat."),
        (None, "No reason given."),
        ("from 203.0.113.9 +1 555 010 7788 0x" + "ab" * 32, "[removed]"),
    ],
)
async def test_an_api_ban_is_published_with_its_reason(
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    api_client: httpx.AsyncClient,
    given: str | None,
    shown: str,
) -> None:
    app = await _primary(db, monkeypatch)
    monkeypatch.setattr(runtime, "_application", app)
    monkeypatch.setenv("ADMIN_API_KEY", "secret-internal-key")
    get_settings.cache_clear()
    body = {"telegram_user_id": BANNED, "channel_id": CHANNEL_A}
    if given:
        body["reason"] = given

    response = await api_client.post(
        "/api/internal/ban", json=body, headers={"X-Admin-Key": "secret-internal-key"}
    )
    await drain_alerts()

    assert response.status_code == 200
    [card] = _records(app, OPS_CHAT)
    assert "the person who runs this bot" in card and shown in card
    assert "203.0.113.9" not in card and "555" not in card and "abab" not in card
    assert _records(app, LOG) == [card]


@pytest.mark.parametrize("data", ["deny", SEVERITY])
async def test_the_installer_is_not_messaged_about_their_own_button(
    db: AsyncSession, data: str
) -> None:
    app = await _no_alerts_chat(db)

    await _tap(f"{data}_{CHANNEL_B}_{BANNED}", ADMIN_B, app)

    assert _records(app, ADMIN_B) == []
    assert len(_records(app, LOG)) == 1


async def test_another_admins_button_ban_goes_to_the_installer(db: AsyncSession) -> None:
    app = await _no_alerts_chat(db)

    await _tap(f"deny_{CHANNEL_B}_{BANNED}", SECOND_ADMIN, app)

    [private] = _records(app, ADMIN_B)
    assert "there is no alerts chat" in private
    assert _records(app, SECOND_ADMIN) == []
    assert len(_records(app, LOG)) == 1


async def test_a_telegram_ban_without_an_alerts_chat_goes_to_the_installer(
    db: AsyncSession,
) -> None:
    app = await _no_alerts_chat(db)

    await _telegram_ban(app, chat=CHANNEL_B)

    assert len(_records(app, ADMIN_B)) == 1
    assert len(_records(app, LOG)) == 1


async def test_ban_records_in_private_share_the_hourly_limit(db: AsyncSession) -> None:
    app = await _no_alerts_chat(db)

    for user_id in range(901, 906):
        await telegram_actions.publish_ban(
            app, CHANNEL_B, user_id, "🚫 Banned by Ada", "Category: other."
        )
    await drain_alerts()

    assert len(_records(app, ADMIN_B)) == telegram_actions.PRIVATE_ALERTS_PER_HOUR
    # The log chat has each ban once: a line, or the record itself over the limit.
    assert len(_records(app, LOG)) == 5


async def test_leaving_and_asking_again_is_not_a_ban(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    app = _bot(CHANNEL_A, ADMIN_A)
    create = AsyncMock(side_effect=RuntimeError("stop at the link"))
    monkeypatch.setattr("singulr.bot.handlers.create_token", create)
    context = MagicMock()
    context.application = app
    context.bot = app.bot

    await handlers.on_chat_member(_member_update(ChatMemberMember, ChatMemberLeft, actor=BANNED), context)
    request = test_review_findings._join_request(BANNED)
    with pytest.raises(RuntimeError):
        await handlers.on_join_request(request, context)
    await drain_alerts()

    assert await _bans(db) == []
    create.assert_awaited_once()
    app.bot.decline_chat_join_request.assert_not_awaited()
    app.bot.ban_chat_member.assert_not_awaited()


async def test_installer_gets_own_reason_without_any_other_record(db: AsyncSession) -> None:
    app = await _no_alerts_chat(db, log=False)
    await _tap(f"deny_{CHANNEL_B}_{BANNED}", ADMIN_B, app)
    [record] = _records(app, ADMIN_B)
    assert "denied the verification request" in record


async def test_admin_removal_with_left_status_records_a_local_ban(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_A, ADMIN_A), _profile(BANNED))
    app = _bot(CHANNEL_A, ADMIN_A)
    context = MagicMock(application=app, bot=app.bot)
    update = _member_update(ChatMemberMember, ChatMemberLeft, actor=ADMIN_A)
    await handlers.on_chat_member(update, context)
    await drain_alerts()
    [ban] = await _bans(db)
    assert ban.telegram_user_id == BANNED and not ban.shared
    assert "removed" in _records(app, OPS_CHAT)[0]


async def test_digest_retains_each_reason_across_rotation(db: AsyncSession, monkeypatch) -> None:
    app = await _no_alerts_chat(db, log=False)
    monkeypatch.setattr(telegram_actions, "HELD_CARDS_BEFORE_DIGEST", 0)
    for i in range(40):
        await telegram_actions.log_to_ops_channel(
            app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=900+i,
            reason=f"case {i} " + "x" * 125,
        )
    await drain_alerts()
    messages = [t for c, t in _sent(app) if c == ADMIN_B]
    assert all(len(t) <= 4096 for t in messages)
    for i in range(40):
        assert any(f"{900+i}: case {i} " in t for t in messages)


async def test_global_ban_without_primary_notifies_only_operator(db, monkeypatch):
    from singulr.api.verify import InternalBanBody, _publish_api_ban

    app = _bot(CHANNEL_A, ADMIN_A)
    monkeypatch.setattr(runtime, "_application", app)
    monkeypatch.setenv("CHANNEL_ID", "0")
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", str(ADMIN_A))
    get_settings.cache_clear()
    try:
        await _publish_api_ban(InternalBanBody(telegram_user_id=BANNED, reason="raid"))
        await drain_alerts()
        [(recipient, message)] = _sent(app)
        assert recipient == ADMIN_A and "raid" in message and str(BANNED) in message
    finally:
        get_settings.cache_clear()


async def test_existing_ban_renotifies_installer_on_request(db):
    app = await _no_alerts_chat(db, log=False)
    await _tap(f"deny_{CHANNEL_B}_{BANNED}", ADMIN_B, app)
    app.bot.send_message.reset_mock()
    request = test_review_findings._join_request(BANNED)
    request.chat_join_request.chat.id = CHANNEL_B
    context = MagicMock(application=app, bot=app.bot)
    await handlers.on_join_request(request, context)
    await drain_alerts()
    assert any(c == ADMIN_B and "ban applies" in t for c, t in _sent(app))


async def test_a_database_error_after_the_removal_does_not_lose_the_notice(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _primary(db, monkeypatch)
    failing = AsyncMock(side_effect=OperationalError("DELETE", {}, Exception("gone")))
    monkeypatch.setattr(handlers, "remove_waiting", failing)

    with pytest.raises(OperationalError):
        await handlers.apply_verification_decision(
            app,
            decision="block",
            telegram_user_id=BANNED,
            channel_id=CHANNEL_A,
            reason="Known banned device fingerprint and IP address",
        )
    await drain_alerts()

    failing.assert_awaited_once()
    [card] = [text for to, text in _sent(app) if to == OPS_CHAT]
    assert "Known banned device fingerprint and IP address" in card
