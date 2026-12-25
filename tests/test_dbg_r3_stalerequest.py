"""Round 3, stale requests: links never used, dead-link texts and what outlives a link."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy import delete, select, update
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, RetryAfter, TimedOut

from singulr.bot import handlers
from singulr.config import VERIFICATION_SENTENCE, get_settings
from singulr.db import SessionLocal
from singulr.main import app as web
from singulr.models import ChatRole, VerificationToken, WaitingPerson
from singulr.services import retention
from singulr.services.tokens import MAX_TOKENS_PER_USER_CHANNEL_PER_24H, create_token
from singulr.services.waiting import waiting_people
from tests.test_dbg_r2_joinflow import CHAT, USER, _ask_to_join, _bot_app, _sent, file_db
from tests.verify_helpers import challenge_proof_for, drain_alerts

__all__ = ["file_db"]

ADMIN = 42
STATIC = Path(__file__).resolve().parents[1] / "static"


@pytest.fixture(autouse=True)
def _links_of_unregistered_chats_work() -> None:
    """These tests keep the real check of the link's chat (see conftest)."""


async def _protect() -> None:
    async with SessionLocal() as session:
        session.add(ChatRole(chat_id=CHAT, role="channel", title="Harbor"))
        await session.commit()


async def _unprotect() -> None:
    async with SessionLocal() as session:
        await session.execute(delete(ChatRole).where(ChatRole.chat_id == CHAT))
        await session.commit()


async def _age(days: int) -> None:
    """Make every stored link and wait that many days old."""
    old = datetime.now(UTC) - timedelta(days=days)
    async with SessionLocal() as session:
        await session.execute(
            update(VerificationToken).values(
                created_at=old, expires_at=old + timedelta(minutes=10)
            )
        )
        await session.execute(update(WaitingPerson).values(created_at=old))
        await session.commit()


async def _send_verify(app: MagicMock) -> str:
    message = MagicMock()
    message.reply_text = AsyncMock()
    user = MagicMock(
        id=USER, username="ann", first_name="Ann", last_name=None, language_code="en"
    )
    await handlers.start_command(
        MagicMock(effective_user=user, message=message), MagicMock(application=app)
    )
    return message.reply_text.await_args.args[0]


async def _listed() -> list[int]:
    async with SessionLocal() as session:
        return [person.user_id for person in await waiting_people(session, [CHAT])]


# --- a request whose link was never used (spec-further:0) ------------------------


async def test_a_request_whose_link_was_never_used_is_closed_at_14_days(file_db: None) -> None:
    await _protect()
    app = _bot_app()
    await _ask_to_join(app, CHAT)
    assert await _listed() == []
    app.bot.send_message.reset_mock()

    await _age(13)
    assert await retention.close_old_requests(app) == 0
    await _age(15)
    assert await retention.close_old_requests(app) == 1

    app.bot.decline_chat_join_request.assert_awaited_once_with(chat_id=CHAT, user_id=USER)
    assert [chat for chat, text in _sent(app) if "timed out" in text] == [USER]


async def test_verify_still_gives_a_link_after_7_days(file_db: None) -> None:
    await _protect()
    app = _bot_app()
    await _ask_to_join(app, CHAT)
    await _age(10)

    assert "/verify?token=" in await _send_verify(app)


async def test_a_wait_ended_by_a_verify_link_is_still_closed(file_db: None) -> None:
    await _protect()
    app = _bot_app()
    app.bot.send_message = AsyncMock(side_effect=[RuntimeError("blocked"), None, None])
    await _ask_to_join(app, CHAT)
    assert await _listed() == [USER]
    await _send_verify(app)
    assert await _listed() == []

    app.bot.send_message = AsyncMock()
    await _age(15)

    assert await retention.close_old_requests(app) == 1
    app.bot.decline_chat_join_request.assert_awaited_once()


async def test_a_rate_limited_request_is_closed_too(file_db: None) -> None:
    await _protect()
    async with SessionLocal() as session:
        for _ in range(MAX_TOKENS_PER_USER_CHANNEL_PER_24H):
            await create_token(session, USER, CHAT)
    app = _bot_app()
    await _ask_to_join(app, CHAT)
    told = _sent(app)[-1][1]
    assert "too many" in told
    # Their request is still open, so asking to join again is not on offer.
    assert "send /verify" in told.lower() and "ask again" not in told

    await _age(15)

    assert await retention.close_old_requests(app) == 1


async def _waits() -> int:
    async with SessionLocal() as session:
        return len((await session.scalars(select(WaitingPerson))).all())


async def test_a_sent_link_of_an_unprotected_chat_is_deleted_without_telegram(
    file_db: None,
) -> None:
    await _protect()
    app = _bot_app()
    await _ask_to_join(app, CHAT)
    await _unprotect()
    app.bot.reset_mock()

    await _age(13)
    assert await retention.close_old_requests(app) == 0
    assert await _waits() == 1
    await _age(15)
    assert await retention.close_old_requests(app) == 1

    assert await _waits() == 0
    assert app.bot.mock_calls == []


async def test_a_gone_request_of_an_unused_link_is_closed_without_a_message(
    file_db: None,
) -> None:
    """Withdrawn, or declined by an admin in Telegram: nothing of theirs timed out."""
    await _protect()
    app = _bot_app()
    await _ask_to_join(app, CHAT)
    app.bot.decline_chat_join_request = AsyncMock(side_effect=BadRequest("Hide_requester_missing"))
    app.bot.send_message.reset_mock()
    await _age(15)

    assert await retention.close_old_requests(app) == 1

    assert await _waits() == 0
    assert [chat for chat, _ in _sent(app)] == []


# --- dead-link texts (texts:0) ---------------------------------------------------


async def test_the_link_dm_says_how_to_get_a_new_link(file_db: None) -> None:
    await _protect()
    app = _bot_app()
    await _ask_to_join(app, CHAT)

    assert "send /verify" in _sent(app)[-1][1]


async def _submit_body(client: httpx.AsyncClient, token: str, **env: object) -> dict:
    proof = await challenge_proof_for(client, token, visitor_id="vis-r3")
    gaps = (130, 210, 170, 320, 150, 260, 190, 110, 240, 180)
    keys, at = [], 0
    for index in range(60):
        at += gaps[index % len(gaps)] + (index * 37) % 97
        keys.append({"key": "abcdefgh"[index % 8], "down": at, "up": at + 60 + index % 40})
    return {
        "token": token,
        "visitor_id": "vis-r3",
        "device_type": "desktop",
        "typed_text": VERIFICATION_SENTENCE,
        "keystrokes": keys,
        "privacy_accepted": True,
        "env_flags": {"plugins_count": 3, "languages_count": 2, **env},
        "challenge_proof": proof,
    }


async def _new_token() -> str:
    async with SessionLocal() as session:
        return await create_token(session, USER, CHAT, join_display_name="Ann Lee")


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=web), base_url="http://test")


async def test_a_used_link_says_to_send_verify(file_db: None) -> None:
    await _protect()
    async with _client() as client:
        body = await _submit_body(client, await _new_token())
        assert (await client.post("/api/verify/submit", json=body)).status_code == 200
        again = await client.post("/api/verify/submit", json=body)

    assert again.json()["detail"]["code"] == "link_used"
    assert "send /verify" in again.json()["detail"]["message"]


@pytest.mark.parametrize(
    "start, end",
    [
        ("function showExpiredLink(", "\n}"),
        ("const OTHER_BROWSER_MESSAGE", ";\n"),
        ("async function handlePrecheckFailure(", "\n}"),
    ],
)
def test_the_page_says_to_send_verify_for_a_dead_link(start: str, end: str) -> None:
    script = (STATIC / "verify.js").read_text(encoding="utf-8")
    part = script[script.index(start) :]
    part = part[: part.index(end)]

    assert "/verify" in part
    assert "join again" not in part and "join the chat again" not in part


# --- a link for a chat that is no longer protected (extra:0) ---------------------


async def test_a_link_of_a_removed_chat_admits_nobody(
    file_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _protect()
    bot = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot)
    token = await _new_token()
    async with _client() as client:
        body = await _submit_body(client, token)
        await _unprotect()
        submitted = await client.post("/api/verify/submit", json=body)
        opened = await client.post(
            "/api/verify/precheck", json={"token": token, "visitor_id": "vis-r3"}
        )
    await drain_alerts()

    for response in (submitted, opened):
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["code"] == "chat_not_protected"
    bot.bot.approve_chat_join_request.assert_not_awaited()


async def test_a_link_of_the_configured_chat_works_without_a_record(
    file_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CHANNEL_ID-only install never registers its chat."""
    monkeypatch.setenv("CHANNEL_ID", str(CHAT))
    get_settings.cache_clear()
    bot = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot)
    token = await _new_token()
    async with _client() as client:
        opened = await client.post(
            "/api/verify/precheck", json={"token": token, "visitor_id": "vis-r3"}
        )
        assert opened.status_code == 200, opened.text
        body = await _submit_body(client, token)
        submitted = await client.post("/api/verify/submit", json=body)
    await drain_alerts()

    assert submitted.json() == {"decision": "approve"}


async def test_a_link_of_a_chat_that_removed_the_bot_is_told_it_could_not_complete(
    file_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule X19b keeps its own answer: the chat is unprotected because the bot was removed."""
    await _protect()
    bot = _bot_app()
    bot.bot.get_chat_member = AsyncMock(return_value=MagicMock(status=ChatMemberStatus.LEFT))
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot)
    token = await _new_token()
    async with _client() as client:
        body = await _submit_body(client, token)
        await _unprotect()
        submitted = await client.post("/api/verify/submit", json=body)
    await drain_alerts()

    assert submitted.json() == {"decision": "unavailable"}
    bot.bot.approve_chat_join_request.assert_not_awaited()


# --- an old review card after a later admission (extra:2) ------------------------


async def _tap_deny(app: MagicMock) -> list[str]:
    query = MagicMock()
    query.data = f"deny_{CHAT}_{USER}"
    query.from_user.id = ADMIN
    query.answer = AsyncMock()
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status=ChatMemberStatus.ADMINISTRATOR)
    )
    query.message.reply_text = AsyncMock()
    await handlers.on_callback(MagicMock(callback_query=query), MagicMock(application=app))
    await drain_alerts()
    return [call.args[0] for call in query.message.reply_text.await_args_list]


async def _check(client: httpx.AsyncClient, **env: object) -> str:
    body = await _submit_body(client, await _new_token(), **env)
    return (await client.post("/api/verify/submit", json=body)).json()["decision"]


async def test_deny_on_an_old_card_does_not_ban_someone_admitted_since(
    file_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _protect()
    bot = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot)
    async with _client() as client:
        assert await _check(client, webdriver=True) == "pending"
        assert await _check(client) == "approve"
    await drain_alerts()

    said = await _tap_deny(bot)

    bot.bot.ban_chat_member.assert_not_awaited()
    assert "admitted after" in said[-1] and "member list" in said[-1]


async def test_deny_still_bans_a_member_whose_newest_check_was_held(
    file_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member checked again and held keeps a member's record: the card still works."""
    await _protect()
    bot = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot)
    async with _client() as client:
        assert await _check(client) == "approve"
        assert await _check(client, webdriver=True) == "pending"
    await drain_alerts()

    await _tap_deny(bot)

    bot.bot.ban_chat_member.assert_awaited_once()


# --- a flood wait on the read before an approval (extra:6) -----------------------


@pytest.mark.parametrize("flooded", [{1}, {1, 2}, {2}], ids=["first", "twice", "second"])
async def test_a_short_flood_wait_before_approving_is_waited_out(
    file_db: None, monkeypatch: pytest.MonkeyPatch, flooded: set[int]
) -> None:
    await _protect()
    app = _bot_app()
    answer = app.bot.get_chat_member.side_effect
    reads = [0]

    # The second read is grant_access's own: floods on the first never reach it.
    def member(chat_id, user_id):
        if user_id == USER:
            reads[0] += 1
            if reads[0] in flooded:
                raise RetryAfter(1)
        return answer(chat_id, user_id)

    app.bot.get_chat_member.side_effect = member
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    result = await handlers.apply_verification_decision(
        app, decision="approve", telegram_user_id=USER, channel_id=CHAT
    )
    monkeypatch.undo()
    await drain_alerts()

    assert result == "approve"
    app.bot.approve_chat_join_request.assert_awaited_once()


@pytest.mark.parametrize(
    "failure, words",
    [(RetryAfter(1), "admitted after"), (RetryAfter(60), "could not check"), (TimedOut(), "could not check")],
)
async def test_deny_on_an_old_card_does_not_ban_when_the_read_fails(
    file_db: None, monkeypatch: pytest.MonkeyPatch, failure: Exception, words: str
) -> None:
    await _protect()
    bot = _bot_app()
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: bot)
    async with _client() as client:
        assert await _check(client, webdriver=True) == "pending"
        assert await _check(client) == "approve"
    await drain_alerts()
    answer = bot.bot.get_chat_member.side_effect
    left = [1]

    def member(chat_id, user_id):
        if user_id == USER and left[0]:
            left[0] -= 1
            raise failure
        return answer(chat_id, user_id)

    bot.bot.get_chat_member.side_effect = member
    monkeypatch.setattr("asyncio.sleep", AsyncMock())

    said = await _tap_deny(bot)

    bot.bot.ban_chat_member.assert_not_awaited()
    assert words in said[-1]
