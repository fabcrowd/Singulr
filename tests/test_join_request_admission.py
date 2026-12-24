"""Unit tests for join-request admission and ban."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import ChatPermissions
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, Forbidden, TimedOut

from singulr.api.verify import _notify_bot
from singulr.bot.handlers import apply_verification_decision, on_callback
from singulr.config import VERIFICATION_SENTENCE
from singulr.services.telegram_actions import (
    ban_member,
    grant_access,
    log_to_ops_channel,
    notify_user_denied,
    notify_user_result,
)
from singulr.services.tokens import create_token
from verify_helpers import challenge_proof_for
from tests.verify_helpers import drain_alerts

CHANNEL_ID = -1001234567890
USER_ID = 5001


def _mock_app(
    status: str = ChatMemberStatus.LEFT,
    is_member: bool = False,
    chat_type: str = ChatType.SUPERGROUP,
    after: str = ChatMemberStatus.MEMBER,
) -> MagicMock:
    app = MagicMock()
    # ``status`` is the joiner's until approved, then ``after``; the bot is in the chat.
    joiner = {"status": status, "is_member": is_member}

    def member(chat_id, user_id):
        if user_id == app.bot.id:
            return MagicMock(status=ChatMemberStatus.ADMINISTRATOR)
        return MagicMock(**joiner)

    async def approve(**_kwargs):
        joiner.update(status=after, is_member=True)

    app.bot.get_chat_member = AsyncMock(side_effect=member)
    app.bot.get_chat = AsyncMock(return_value=MagicMock(type=chat_type))
    app.bot.approve_chat_join_request = AsyncMock(side_effect=approve)
    app.bot.restrict_chat_member = AsyncMock()
    app.bot.decline_chat_join_request = AsyncMock()
    app.bot.ban_chat_member = AsyncMock()
    return app


def _record_order(app: MagicMock, *names: str) -> MagicMock:
    order = MagicMock()
    for name in names:
        order.attach_mock(getattr(app.bot, name), name)
    return order


@pytest.mark.asyncio
async def test_grant_access_approves_then_lifts_restriction() -> None:
    app = _mock_app(after=ChatMemberStatus.RESTRICTED)
    order = _record_order(app, "approve_chat_join_request", "restrict_chat_member")

    await grant_access(app, CHANNEL_ID, USER_ID)

    app.bot.approve_chat_join_request.assert_awaited_once_with(
        chat_id=CHANNEL_ID, user_id=USER_ID
    )
    app.bot.restrict_chat_member.assert_awaited_once()
    kwargs = app.bot.restrict_chat_member.await_args.kwargs
    assert kwargs["chat_id"] == CHANNEL_ID
    assert kwargs["user_id"] == USER_ID
    assert kwargs["permissions"] == ChatPermissions.all_permissions()
    assert [c[0] for c in order.mock_calls] == [
        "approve_chat_join_request",
        "restrict_chat_member",
    ]


@pytest.mark.asyncio
async def test_grant_access_skips_approve_for_member() -> None:
    app = _mock_app(status=ChatMemberStatus.MEMBER)

    await grant_access(app, CHANNEL_ID, USER_ID)

    app.bot.approve_chat_join_request.assert_not_awaited()
    app.bot.restrict_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_access_skips_approve_for_restricted_member() -> None:
    app = _mock_app(status=ChatMemberStatus.RESTRICTED, is_member=True)

    await grant_access(app, CHANNEL_ID, USER_ID)

    app.bot.approve_chat_join_request.assert_not_awaited()
    app.bot.restrict_chat_member.assert_awaited_once()


@pytest.mark.asyncio
async def test_grant_access_approves_restricted_non_member() -> None:
    app = _mock_app(status=ChatMemberStatus.RESTRICTED, is_member=False)

    await grant_access(app, CHANNEL_ID, USER_ID)

    app.bot.approve_chat_join_request.assert_awaited_once()


@pytest.mark.asyncio
async def test_grant_access_does_not_restrict_in_broadcast_channel() -> None:
    app = _mock_app(chat_type=ChatType.CHANNEL)

    await grant_access(app, CHANNEL_ID, USER_ID)

    app.bot.approve_chat_join_request.assert_awaited_once()
    app.bot.restrict_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_access_propagates_approve_error() -> None:
    app = _mock_app()
    app.bot.approve_chat_join_request.side_effect = BadRequest("Not enough rights")

    with pytest.raises(BadRequest):
        await grant_access(app, CHANNEL_ID, USER_ID)

    app.bot.restrict_chat_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_grant_access_propagates_restrict_error() -> None:
    app = _mock_app(after=ChatMemberStatus.RESTRICTED)
    app.bot.restrict_chat_member.side_effect = BadRequest("Not enough rights")

    with pytest.raises(BadRequest):
        await grant_access(app, CHANNEL_ID, USER_ID)


@pytest.mark.asyncio
async def test_ban_member_declines_request_then_bans() -> None:
    app = _mock_app()
    order = _record_order(app, "decline_chat_join_request", "ban_chat_member")

    await ban_member(app, CHANNEL_ID, USER_ID)

    app.bot.decline_chat_join_request.assert_awaited_once_with(
        chat_id=CHANNEL_ID, user_id=USER_ID
    )
    app.bot.ban_chat_member.assert_awaited_once_with(chat_id=CHANNEL_ID, user_id=USER_ID)
    assert [c[0] for c in order.mock_calls] == [
        "decline_chat_join_request",
        "ban_chat_member",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [BadRequest("Hide_requester_missing"), TimedOut()])
async def test_ban_member_bans_when_decline_fails(error: Exception) -> None:
    app = _mock_app()
    app.bot.decline_chat_join_request.side_effect = error

    await ban_member(app, CHANNEL_ID, USER_ID)

    app.bot.ban_chat_member.assert_awaited_once_with(chat_id=CHANNEL_ID, user_id=USER_ID)


@pytest.mark.asyncio
async def test_ban_member_propagates_ban_error() -> None:
    app = _mock_app()
    app.bot.ban_chat_member.side_effect = BadRequest("not enough rights")

    with pytest.raises(BadRequest):
        await ban_member(app, CHANNEL_ID, USER_ID)


@pytest.mark.asyncio
async def test_approve_decision_alerts_ops_when_admission_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grant = AsyncMock(side_effect=BadRequest("Not enough rights"))
    notify = AsyncMock()
    log_channel = AsyncMock()

    # The log copy is made once the alert has landed somewhere else.
    async def landed(*_args, on_done, **_kwargs):
        await on_done(-1)

    log_ops = AsyncMock(side_effect=landed)
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)
    monkeypatch.setattr("singulr.bot.handlers.log_to_channel", log_channel)
    monkeypatch.setattr("singulr.bot.handlers.log_to_ops_channel", log_ops)
    monkeypatch.setattr(
        "singulr.bot.handlers._ban_history_for_fingerprint", AsyncMock(return_value=None)
    )

    app = _mock_app()
    result = await apply_verification_decision(
        app,
        decision="approve",
        telegram_user_id=5002,
        channel_id=100,
    )

    await drain_alerts()
    assert result == "pending"
    log_ops.assert_awaited_once()
    assert log_ops.await_args.args[1] == "ADMIT_FAILED"
    assert notify.await_args_list == [
        call(app, 5002, approved=True, channel_id=100),
        call(app, 5002, approved=False, held=True),
    ]
    log_channel.assert_awaited_once()
    assert log_channel.await_args.args[1] == "ADMIT_FAILED"
    assert log_channel.await_args.args[2] == log_ops.await_args.kwargs["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "pending"])
async def test_apply_verification_decision_returns_effective_decision(
    monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    for name in ("grant_access", "notify_user_result", "log_to_channel", "log_to_ops_channel"):
        monkeypatch.setattr(f"singulr.bot.handlers.{name}", AsyncMock())
    monkeypatch.setattr(
        "singulr.bot.handlers._ban_history_for_fingerprint", AsyncMock(return_value=None)
    )

    result = await apply_verification_decision(
        _mock_app(), decision=decision, telegram_user_id=5002, channel_id=100
    )

    assert result == decision


@pytest.fixture
def known_person(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests have no database: the chat has a record of whoever is pressed on."""
    monkeypatch.setattr("singulr.bot.handlers.is_known_in_chat", AsyncMock(return_value=True))


@pytest.mark.usefixtures("app_db")
@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["approve_", "permit_"])
async def test_callback_reports_admission_failure_to_admin(
    monkeypatch: pytest.MonkeyPatch, prefix: str,
    known_person: None,
) -> None:
    grant = AsyncMock(side_effect=BadRequest("Not enough rights"))
    notify = AsyncMock()
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant)
    monkeypatch.setattr("singulr.bot.handlers.notify_user_result", notify)

    query = MagicMock()
    query.data = f"{prefix}42_501"
    query.answer = AsyncMock()
    query.from_user.id = 1
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="administrator")
    )
    query.message.reply_text = AsyncMock()
    update = MagicMock(callback_query=query)
    context = MagicMock(application=_mock_app())

    await on_callback(update, context)

    query.message.reply_text.assert_awaited_once()
    assert "Could not admit" in query.message.reply_text.await_args.args[0]
    assert notify.await_args_list == [
        call(context.application, 501, approved=False, held=True),
    ]


@pytest.mark.asyncio
async def test_grant_access_looks_up_chat_before_approving() -> None:
    app = _mock_app()
    order = _record_order(app, "get_chat", "approve_chat_join_request")
    app.bot.get_chat.return_value = MagicMock(type=ChatType.SUPERGROUP)

    await grant_access(app, CHANNEL_ID, USER_ID)

    names = [c[0] for c in order.mock_calls if c[0] in ("get_chat", "approve_chat_join_request")]
    assert names == ["get_chat", "approve_chat_join_request"]


@pytest.mark.asyncio
async def test_grant_access_does_not_approve_when_chat_lookup_fails() -> None:
    app = _mock_app()
    app.bot.get_chat.side_effect = BadRequest("Chat not found")

    with pytest.raises(BadRequest):
        await grant_access(app, CHANNEL_ID, USER_ID)

    app.bot.approve_chat_join_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "approves"),
    [
        (ChatMemberStatus.ADMINISTRATOR, False),
        (ChatMemberStatus.OWNER, False),
        (ChatMemberStatus.BANNED, True),
        (ChatMemberStatus.LEFT, True),
    ],
)
async def test_grant_access_approve_depends_on_status(status: str, approves: bool) -> None:
    app = _mock_app(status=status)

    await grant_access(app, CHANNEL_ID, USER_ID)

    assert app.bot.approve_chat_join_request.await_count == int(approves)


@pytest.mark.asyncio
@pytest.mark.parametrize(("approved", "held"), [(True, False), (False, True)])
async def test_notify_user_result_ignores_send_failure(approved: bool, held: bool) -> None:
    app = _mock_app()
    app.bot.send_message = AsyncMock(side_effect=Forbidden("bot can't initiate"))

    await notify_user_result(app, USER_ID, approved=approved, held=held)

    app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_notify_user_denied_ignores_send_failure() -> None:
    app = _mock_app()
    app.bot.send_message = AsyncMock(side_effect=Forbidden("bot can't initiate"))

    await notify_user_denied(app, USER_ID, "reason")

    app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_admit_failed_alert_offers_retry_button(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "singulr.services.telegram_actions.resolve_admin_ops_chat_id",
        AsyncMock(return_value=-100888777),
    )
    app = _mock_app()
    app.bot.send_message = AsyncMock()

    await log_to_ops_channel(
        app, "ADMIT_FAILED", channel_id=42, user_id=501, body="could not admit"
    )

    await drain_alerts()
    markup = app.bot.send_message.await_args.kwargs["reply_markup"]
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert [b.callback_data for b in buttons] == ["permit_42_501"]


@pytest.mark.asyncio
async def test_notify_bot_returns_effective_decision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: _mock_app())
    monkeypatch.setattr(
        "singulr.api.verify.apply_verification_decision", AsyncMock(return_value="pending")
    )
    payload = {"decision": "approve", "telegram_user_id": 1, "channel_id": 2}

    assert await _notify_bot(payload) == "pending"


@pytest.mark.asyncio
async def test_notify_bot_returns_payload_decision_without_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: None)
    payload = {"decision": "approve", "telegram_user_id": 1, "channel_id": 2}

    assert await _notify_bot(payload) == "approve"


@pytest.mark.asyncio
async def test_submit_reports_pending_when_admission_fails(
    api_client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: _mock_app())
    grant = AsyncMock(side_effect=BadRequest("Not enough rights"))
    monkeypatch.setattr("singulr.bot.handlers.grant_access", grant)
    for name in ("notify_user_result", "log_to_channel", "log_to_ops_channel"):
        monkeypatch.setattr(f"singulr.bot.handlers.{name}", AsyncMock())
    token = await create_token(db_session, telegram_user_id=333, channel_id=99)
    proof = await challenge_proof_for(api_client, token)

    response = await api_client.post(
        "/api/verify/submit",
        json={
            "token": token,
            "visitor_id": "visitor-api-test",
            "device_type": "desktop",
            "typed_text": VERIFICATION_SENTENCE,
            "keystrokes": [
                {"key": "W", "down": 0, "up": 90, "flight": 0},
                {"key": "e", "down": 180, "up": 260, "flight": 90},
                {"key": "l", "down": 420, "up": 500, "flight": 160},
                {"key": "c", "down": 900, "up": 980, "flight": 400},
                {"key": "o", "down": 1500, "up": 1580, "flight": 520},
                {"key": "m", "down": 2400, "up": 2480, "flight": 820},
                {"key": "e", "down": 3200, "up": 3280, "flight": 720},
            ],
            "privacy_accepted": True,
            "env_flags": {},
            "challenge_proof": proof,
        },
    )

    assert response.status_code == 200
    grant.assert_awaited_once()
    assert response.json()["decision"] == "pending"
