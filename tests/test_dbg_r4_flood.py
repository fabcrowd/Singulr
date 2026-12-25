"""A flood in one chat must not hold up the others, and one chat's updates stay in order."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from telegram import Update
from telegram.request import HTTPXRequest

from singulr import db
from singulr.models import ChatRole
from tests import telegram_fake as fake

CHAT_A, CHAT_B = -100111, -100222
JOINER_B = 9999
BOUND_SECONDS = 5


async def _app(monkeypatch, sent: list):
    """The real application, with a transport on which calls about chat A can be held."""
    app, _ = await fake.built_app(monkeypatch)
    inner = HTTPXRequest.do_request
    gate = asyncio.Event()

    async def transport(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        if params.get("chat_id") == CHAT_A:
            await gate.wait()
        if name == "getChatMember":
            user = {"id": params["user_id"], "is_bot": False, "first_name": "x"}
            body = {"ok": True, "result": {"status": "left", "user": user}}
            return 200, json.dumps(body).encode()
        if name == "sendMessage":
            sent.append(params.get("chat_id"))
        return await inner(self, url, method, request_data, **kwargs)

    monkeypatch.setattr(HTTPXRequest, "do_request", transport)
    return app, gate


def _join(app, chat_id: int, user_id: int, update_id: int) -> Update:
    request = {
        "chat": {"id": chat_id, "type": "supergroup", "title": "t"},
        "from": {"id": user_id, "is_bot": False, "first_name": "x"},
        "user_chat_id": user_id,
        "date": int(time.time()),
    }
    return Update.de_json({"update_id": update_id, "chat_join_request": request}, app.bot)


@pytest.mark.parametrize(
    "also_asks_both",
    [
        pytest.param(False, id="unrelated-chats"),
        pytest.param(True, id="someone-asked-to-join-both"),
    ],
)
async def test_a_join_flood_in_one_chat_does_not_delay_another(
    app_db, monkeypatch, also_asks_both
) -> None:
    async with db.SessionLocal() as session:
        session.add(ChatRole(chat_id=CHAT_A, role="channel", title="A", assigned_by=11))
        session.add(ChatRole(chat_id=CHAT_B, role="channel", title="B", assigned_by=22))
        await session.commit()
    sent: list = []
    app, gate = await _app(monkeypatch, sent)
    await app.start()
    try:
        for number in range(40):
            await app.update_queue.put(_join(app, CHAT_A, 1000 + number, number + 1))
        if also_asks_both:
            await app.update_queue.put(_join(app, CHAT_A, 7, 98))
            await app.update_queue.put(_join(app, CHAT_B, 7, 99))
        await app.update_queue.put(_join(app, CHAT_B, JOINER_B, 100))
        try:
            async with asyncio.timeout(BOUND_SECONDS):
                while JOINER_B not in sent:
                    await asyncio.sleep(0.01)
        except TimeoutError:
            pytest.fail("chat B's joiner got no link while chat A's requests were being handled")
    finally:
        gate.set()
        await app.stop()
        await app.shutdown()


class _Work:
    """Stands for a handler: records when it starts and runs until released."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}

    async def run(self, name: str) -> None:
        self.started.append(name)
        await self.gates.setdefault(name, asyncio.Event()).wait()

    def release(self, name: str) -> None:
        self.gates.setdefault(name, asyncio.Event()).set()


async def _feed(app, work: _Work, updates: dict[str, Update]) -> list[asyncio.Task]:
    """Hand the updates to the processor in this order, as the update fetcher does."""
    tasks = [
        asyncio.create_task(app.update_processor.process_update(update, work.run(name)))
        for name, update in updates.items()
    ]
    await _settle()
    return tasks


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _migration(app, chat_id: int, field: str, other_id: int) -> Update:
    message = {
        "message_id": 1,
        "date": int(time.time()),
        "chat": {"id": chat_id, "type": "supergroup", "title": "t"},
        field: other_id,
    }
    return Update.de_json({"update_id": 1, "message": message}, app.bot)


@pytest.mark.parametrize(
    "first, second",
    [
        pytest.param(("join", CHAT_A, 1), ("join", CHAT_A, 2), id="same-chat"),
        pytest.param(("join", CHAT_A, 1), ("join", CHAT_B, 1), id="same-person"),
        pytest.param(("join", CHAT_A, 1), ("private", 1, 1), id="join-then-private"),
        pytest.param(("moved_to", -500, CHAT_A), ("moved_from", CHAT_A, -500), id="upgrade"),
    ],
)
async def test_updates_that_share_a_chat_or_person_stay_in_order(
    monkeypatch, first, second
) -> None:
    app, _ = await fake.built_app(monkeypatch)

    def build(spec) -> Update:
        kind, chat_id, other = spec
        if kind == "join":
            return _join(app, chat_id, other, 1)
        if kind == "private":
            return fake.command(app, "/start", chat_id=chat_id, user_id=other)
        field = "migrate_to_chat_id" if kind == "moved_to" else "migrate_from_chat_id"
        return _migration(app, chat_id, field, other)

    work = _Work()
    tasks = await _feed(app, work, {"first": build(first), "second": build(second)})
    assert work.started == ["first"]
    work.release("first")
    await _settle()
    assert work.started == ["first", "second"]
    work.release("second")
    await asyncio.gather(*tasks)
    await app.shutdown()


async def test_different_chats_run_together_up_to_the_cap(monkeypatch) -> None:
    from singulr.bot.update_order import MAX_CHATS_AT_ONCE

    app, _ = await fake.built_app(monkeypatch)
    work = _Work()
    count = MAX_CHATS_AT_ONCE + 1
    updates = {str(n): _join(app, -1000 - n, 1 + n, n + 1) for n in range(count)}
    tasks = await _feed(app, work, updates)
    assert work.started == [str(n) for n in range(MAX_CHATS_AT_ONCE)]
    work.release("0")
    await _settle()
    assert work.started[-1] == str(MAX_CHATS_AT_ONCE)
    for name in updates:
        work.release(name)
    await asyncio.gather(*tasks)
    await app.shutdown()


ADMIN, OTHER_ADMIN, PERSON = 11, 22, 7


def _member_change(app, chat_id: int, user_id: int) -> Update:
    """An admin adds the person to the chat."""
    member = {"id": user_id, "is_bot": False, "first_name": "x"}
    change = {
        "chat": {"id": chat_id, "type": "supergroup", "title": "t"},
        "from": {"id": 33, "is_bot": False, "first_name": "x"},
        "date": int(time.time()),
        "old_chat_member": {"status": "left", "user": member},
        "new_chat_member": {"status": "member", "user": member},
    }
    return Update.de_json({"update_id": 3, "chat_member": change}, app.bot)


def _tap(app, data: str, admin: int = ADMIN) -> Update:
    return fake.press(app, data, chat_id=admin, user_id=admin)


async def _run_in_turn(app, work: _Work, updates: dict[str, Update]) -> None:
    """Each update starts only when the one before it has finished."""
    tasks = await _feed(app, work, updates)
    names = list(updates)
    for number, name in enumerate(names, 1):
        assert work.started == names[:number]
        work.release(name)
        await _settle()
    await asyncio.gather(*tasks)


ABOUT = f"{CHAT_A}_{PERSON}"


@pytest.mark.parametrize(
    "first, second",
    [
        pytest.param(f"approve_{ABOUT}", f"deny_{ABOUT}", id="approve-deny"),
        pytest.param(f"permit_{ABOUT}", f"ban_{ABOUT}", id="permit-ban"),
        pytest.param(f"letin_{ABOUT}", f"decline_{ABOUT}", id="letin-decline"),
        pytest.param(f"ban_sev_low_0_{ABOUT}", f"details_{ABOUT}", id="ban-step-details"),
        pytest.param(f"apl_ok_{CHAT_A}_3", f"apl_no_{CHAT_A}_3", id="appeal"),
        pytest.param(f"approve_{ABOUT}", "join", id="tap-then-join"),
        pytest.param("join", f"deny_{ABOUT}", id="join-then-tap"),
        pytest.param(f"approve_{ABOUT}", "member", id="tap-then-member-change"),
        pytest.param("member", f"deny_{ABOUT}", id="member-change-then-tap"),
    ],
)
async def test_what_concerns_one_person_in_one_chat_stays_in_order(
    monkeypatch, first, second
) -> None:
    app, _ = await fake.built_app(monkeypatch)

    def build(spec: str, admin: int) -> Update:
        if spec == "join":
            return _join(app, CHAT_A, PERSON, 1)
        if spec == "member":
            return _member_change(app, CHAT_A, PERSON)
        return _tap(app, spec, admin)

    updates = {"first": build(first, ADMIN), "second": build(second, OTHER_ADMIN)}
    await _run_in_turn(app, _Work(), updates)
    await app.shutdown()


async def test_a_request_waiting_on_another_chat_is_passed_but_stays_in_order(
    monkeypatch,
) -> None:
    app, _ = await fake.built_app(monkeypatch)
    work = _Work()
    updates = {
        "asks-a": _join(app, CHAT_A, PERSON, 1),
        "asks-b": _join(app, CHAT_B, PERSON, 2),
        "added-to-b": _member_change(app, CHAT_B, PERSON),
        "other-b": _join(app, CHAT_B, JOINER_B, 3),
    }
    tasks = await _feed(app, work, updates)
    assert work.started == ["asks-a", "other-b"]
    work.release("asks-a")
    await _settle()
    assert work.started == ["asks-a", "other-b", "asks-b"]
    work.release("asks-b")
    await _settle()
    assert work.started[-1] == "added-to-b"
    for name in updates:
        work.release(name)
    await asyncio.gather(*tasks)
    await app.shutdown()


async def test_a_request_waiting_on_a_tap_is_passed_by_the_next_one(monkeypatch) -> None:
    app, _ = await fake.built_app(monkeypatch)
    work = _Work()
    updates = {
        "tap": _tap(app, f"approve_{ABOUT}"),
        "same-person": _join(app, CHAT_A, PERSON, 1),
        "other-person": _join(app, CHAT_A, JOINER_B, 2),
    }
    tasks = await _feed(app, work, updates)
    assert work.started == ["tap", "other-person"]
    for name in updates:
        work.release(name)
    await asyncio.gather(*tasks)
    await app.shutdown()
