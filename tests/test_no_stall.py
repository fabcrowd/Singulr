"""Nobody can stall the bot: alerts are sent in the background and strangers get no work."""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from telegram.error import Forbidden, RetryAfter

from singulr.bot import handlers
from singulr.services import telegram_actions
from tests import telegram_fake as fake
from tests import test_review_findings
from tests.test_ban_scoping import CHANNEL_B, _add
from tests.test_review_findings import ADMIN_B, _app, _channel, _sent
from tests.verify_helpers import delivered_alerts, drain_alerts

OPS_B = -100902
STALL_BOUND_SECONDS = 2
STRANGER = 4242

db = test_review_findings.db


def _outbound():
    from singulr.services import outbound

    return outbound


def _ops_chat():
    from singulr.models import ChatRole

    return ChatRole(chat_id=OPS_B, role="ops", attached_channel_id=CHANNEL_B)


def _destination(chat_id: int, send):
    async def route():
        yield _outbound().Destination(chat_id, send)

    return route()


def _submit(chat_id: int, send, *, droppable: bool = True) -> asyncio.Future:
    return _outbound().sender.submit(
        chat_id, _destination(chat_id, send), droppable=droppable
    )


# --- the update loop ------------------------------------------------------------


async def test_commands_from_a_non_admin_do_not_delay_others(
    app_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, calls = await fake.built_app(monkeypatch)
    await app.start()
    try:
        for number in range(1, 101):
            await app.update_queue.put(
                fake.command(app, "/held", chat_id=fake.GROUP, user_id=fake.MEMBER, update_id=number)
            )
        started = time.monotonic()
        await app.update_queue.put(
            fake.command(app, "/start", chat_id=STRANGER, user_id=STRANGER, update_id=200)
        )
        async with asyncio.timeout(STALL_BOUND_SECONDS):
            await app.update_queue.join()
        delay = time.monotonic() - started
        print(f"unrelated update delayed by {delay:.3f}s")
        assert calls.to(STRANGER) == ["sendMessage"]
        assert calls.to(fake.GROUP).count("sendMessage") == 0
        assert [name for name, _ in calls].count("getChatAdministrators") == 1
    finally:
        await app.stop()
        await app.shutdown()


def test_no_rate_limiter_on_the_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    from singulr.config import get_settings

    monkeypatch.setenv("BOT_TOKEN", "123456:TEST-token")
    get_settings.cache_clear()
    assert getattr(handlers.build_bot_application().bot, "rate_limiter", None) is None


COMMANDS = [
    "/start",
    "/verify",
    "/held",
    "/reverify 5",
    "/reset",
    "/security",
    "/cancel",
    "/setup",
    "/help",
    "/readme",
    "/dashboard",
]
BUTTONS = [
    f"verifych_{CHANNEL_B}",
    f"approve_{CHANNEL_B}_5",
    f"permit_{CHANNEL_B}_5",
    f"deny_{CHANNEL_B}_5",
    f"details_{CHANNEL_B}_5",
    f"ban_{CHANNEL_B}_5",
    f"ban_cat_spam_{CHANNEL_B}_5",
    f"ban_sev_high_0_{CHANNEL_B}_5",
    f"ban_cancel_{CHANNEL_B}",
    f"chatsetup_ops_{fake.GROUP}",
    f"chatattach_ops_{fake.GROUP}_{CHANNEL_B}",
    f"setup_rm_{CHANNEL_B}",
    f"setup_link_{CHANNEL_B}",
    f"setup_pv_{CHANNEL_B}",
    "reset_confirm",
    "sec_preset_open",
    "readme_show",
    "dash_home:1",
    f"dash_chat:{CHANNEL_B}",
    f"dash_log:{CHANNEL_B}:1",
    f"dash_file:{CHANNEL_B}",
]


@pytest.mark.parametrize("text", COMMANDS)
async def test_non_admin_command_in_a_group_gets_no_reply(
    app_db, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    app, calls = await fake.built_app(monkeypatch)
    calls.clear()
    await app.process_update(fake.command(app, text, chat_id=fake.GROUP, user_id=fake.MEMBER))
    assert [name for name, _ in calls if name != "getChatAdministrators"] == []
    await app.shutdown()


@pytest.mark.parametrize("data", BUTTONS)
async def test_non_admin_button_in_a_group_is_only_acknowledged(
    app_db, monkeypatch: pytest.MonkeyPatch, data: str
) -> None:
    app, calls = await fake.built_app(monkeypatch)
    calls.clear()
    await app.process_update(fake.press(app, data, chat_id=fake.GROUP, user_id=fake.MEMBER))
    assert [name for name, _ in calls if name != "getChatAdministrators"] == [
        "answerCallbackQuery"
    ]
    await app.shutdown()


async def test_group_admin_and_private_stranger_still_get_replies(
    app_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, calls = await fake.built_app(monkeypatch)
    await app.process_update(
        fake.command(app, "/reset", chat_id=fake.GROUP, user_id=fake.GROUP_ADMIN)
    )
    await app.process_update(fake.command(app, "/start", chat_id=STRANGER, user_id=STRANGER))
    assert calls.to(fake.GROUP) == ["getChatAdministrators", "sendMessage"]
    assert calls.to(STRANGER) == ["sendMessage"]
    await app.shutdown()


# --- /held in private -----------------------------------------------------------


def _held_update(user_id: int, app: MagicMock) -> tuple:
    update = MagicMock()
    update.effective_chat.id = user_id
    update.effective_chat.type = "private"
    update.effective_user.id = user_id
    update.message.reply_text = AsyncMock()
    context = MagicMock()
    context.application = app
    return update, context


async def test_private_held_costs_a_stranger_only_the_admin_check(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _ops_chat())
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    update, context = _held_update(STRANGER, app)
    await handlers.held_command(update, context)
    update.message.reply_text.assert_awaited_once_with(handlers.NOT_ADMIN_TEXT)
    # One membership question per protected chat, as /security asks, and nothing else.
    assert {name for name, _, _ in app.bot.mock_calls} == {"get_chat_member"}
    assert len(app.bot.mock_calls) == len(await handlers._protected_chats())


async def test_private_held_serves_a_stored_installer(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B))
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    update, context = _held_update(ADMIN_B, app)
    await handlers.held_command(update, context)
    update.message.reply_text.assert_awaited_once_with("Nobody is held right now.")


# --- the outbound sender --------------------------------------------------------


async def test_a_flood_wait_in_one_chat_does_not_delay_another() -> None:
    flooded = AsyncMock(side_effect=[RetryAfter(8), None])
    other = AsyncMock()
    _submit(-5, flooded)
    async with asyncio.timeout(1):
        assert await _submit(-6, other) == -6
    assert flooded.await_count == 1
    _outbound().sender.reset()


async def test_alerts_for_one_chat_are_sent_in_order() -> None:
    order: list[int] = []

    def sending(number: int):
        async def send() -> None:
            await asyncio.sleep(0)
            order.append(number)

        return send

    for number in range(20):
        _submit(-5, sending(number))
    await drain_alerts()
    assert order == list(range(20))


async def test_flood_waits_are_bounded_then_the_next_destination_is_tried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outbound = _outbound()
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(outbound, "_sleep", sleep)
    flooded = AsyncMock(side_effect=RetryAfter(100_000))
    fallback = AsyncMock()

    async def route():
        yield outbound.Destination(-5, flooded)
        yield outbound.Destination(-6, fallback)

    result = outbound.sender.submit(-5, route(), droppable=False)
    assert await delivered_alerts() == [-6]
    assert result.result() == -6
    # A wait longer than the limit is never retried inside itself.
    assert (flooded.await_count, waits) == (1, [])

    flooded = AsyncMock(side_effect=RetryAfter(outbound.MAX_FLOOD_WAIT_SECONDS))
    result = outbound.sender.submit(-5, route(), droppable=False)
    await drain_alerts()
    assert result.result() == -6
    assert flooded.await_count == outbound.MAX_SEND_TRIES
    assert waits == [outbound.MAX_FLOOD_WAIT_SECONDS] * (outbound.MAX_SEND_TRIES - 1)


async def test_a_full_queue_drops_informational_alerts_first_then_the_oldest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    outbound = _outbound()
    monkeypatch.setattr(outbound, "MAX_QUEUED_PER_CHAT", 3)
    release = asyncio.Event()
    sent: list[str] = []

    def sending(name: str):
        async def send() -> None:
            await release.wait()
            sent.append(name)

        return send

    first = _submit(-5, sending("in flight"))
    await asyncio.sleep(0)
    held = _submit(-5, sending("held"), droppable=False)
    old = _submit(-5, sending("old"))
    new = _submit(-5, sending("new"))
    newer = _submit(-5, sending("newer"))
    extra = [_submit(-5, sending(f"waiting{n}"), droppable=False) for n in range(3)]
    late = _submit(-5, sending("late"))
    release.set()
    assert await delivered_alerts() == [-5] * 4
    assert sent == ["in flight", "waiting0", "waiting1", "waiting2"]
    assert [f.result() for f in (held, old, new, newer, late)] == [None] * 5
    assert [f.result() for f in (first, *extra)] == [-5] * 4
    assert outbound.sender.dropped == 5
    assert "The queue for chat -5 is full: dropped a message (5 dropped so far)" in caplog.text


async def test_close_drains_for_a_bounded_time_and_counts_what_is_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def never() -> None:
        await asyncio.Event().wait()

    results = [_submit(-5, never) for _ in range(3)]
    async with asyncio.timeout(1):
        await _outbound().sender.close(0.05)
    assert [result.result() for result in results] == [None] * 3
    assert "3 admin alerts were not sent before shutdown" in caplog.text


def _blocked_app() -> tuple[MagicMock, asyncio.Event]:
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    release = asyncio.Event()

    async def send(**kwargs):
        if kwargs["chat_id"] < 0:
            await release.wait()

    app.bot.send_message.side_effect = send
    return app, release


async def test_the_late_request_alert_goes_through_the_sender(db: AsyncSession) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _ops_chat())
    app, release = _blocked_app()
    app.bot_data = {}
    app.job_queue = None
    async with asyncio.timeout(1):
        await handlers._queue_stale_request(
            app, CHANNEL_B, SimpleNamespace(id=9, first_name="J", last_name=None, username=None)
        )
    release.set()
    await drain_alerts()
    assert [chat for chat, _ in _sent(app)] == [OPS_B]


async def test_stopping_the_bot_drains_the_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _calls = await fake.built_app(monkeypatch)
    send = AsyncMock()
    await app.start()
    _submit(-5, send)
    await app.stop()
    send.assert_awaited_once()
    await app.shutdown()


async def test_an_undeliverable_alert_is_logged_once(
    db: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    await _add(db, _channel(CHANNEL_B, ADMIN_B), _ops_chat())
    app = _app({(CHANNEL_B, ADMIN_B): "administrator"})
    app.bot.send_message.side_effect = Forbidden("blocked")
    with caplog.at_level(logging.ERROR):
        await telegram_actions.log_to_ops_channel(
            app, "PENDING_REVIEW", channel_id=CHANNEL_B, user_id=7
        )
        await drain_alerts()
    assert [r.message for r in caplog.records if r.levelno >= logging.ERROR] == [
        f"Nobody could be told about an alert for chat {CHANNEL_B}"
    ]
