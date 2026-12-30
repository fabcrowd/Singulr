"""Found by scripts/stress.py: a denied joiner needed two database connections at once.

The request kept its own connection while the bot action opened another. With the default
pool (5 and 10 overflow) enough denials at the same moment left every connection held by
a request that waited for a second one: all of them, and every other request, failed after
30 seconds with sqlalchemy.exc.TimeoutError. A pool of one shows it with one joiner.

Every path below runs on a pool of one and checks two things: nothing ever waited for a
connection in vain (also where the caller swallows the error), and no Telegram call was
made by a task that held one.
"""

from __future__ import annotations

import asyncio
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from sqlalchemy import event, select, text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from telegram.error import BadRequest, RetryAfter

from singulr.bot import appeals, chat_setup, handlers
from singulr.config import VERIFICATION_SENTENCE
from singulr.db import Base, SessionLocal, engine
from singulr.models import AppealRecord, Ban, ChatRole, Profile, VerificationToken
from singulr.services.hashing import hash_device_token, hash_fingerprint
from singulr.services.matching import Decision, MatchResult
from singulr.services.outbound import sender
from singulr.services.tokens import create_token
from singulr.services.verify_session import compute_challenge_proof
from singulr.services.waiting import NOT_REMOVED, UNDECIDED, waiting_people

CHAT = -1001000000042
GROUP = -1001000000043
ADMIN = 7
JOINER = 2
MEMBER = 3
TOKEN = "a-banned-browser-token-0001"


class _Bot:
    """Telegram, noting every call made by a task that holds a database connection."""

    id = 999

    def __init__(self, holding) -> None:
        self.holding = holding
        self.calls: list[str] = []
        self.held: list[str] = []
        self.fails: dict[str, Exception] = {}
        self.members: set[int] = set()

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.calls.append(name)
            if self.holding():
                self.held.append(name)
            if name in self.fails:
                raise self.fails.pop(name)
            if name == "get_chat_member":
                user_id = kwargs.get("user_id", args[-1] if args else 0)
                return self._member(user_id)
            if name == "approve_chat_join_request":
                self.members.add(kwargs["user_id"])
            if name == "get_chat":
                return SimpleNamespace(
                    id=CHAT, title="Room", linked_chat_id=None, username=None,
                    invite_link=None, type="supergroup",
                )
            if name == "get_chat_administrators":
                return []
            if name == "get_me":
                return SimpleNamespace(id=self.id, username="singulr_bot")
            return SimpleNamespace(message_id=1, total_count=0, invite_link="https://t.me/+x")

        return call

    def _member(self, user_id: int) -> SimpleNamespace:
        status = "left"
        if user_id == ADMIN:
            status = "administrator"
        elif user_id == self.id:
            status = "administrator"
        elif user_id in self.members:
            status = "member"
        user = SimpleNamespace(
            id=user_id, username=None, first_name="Alex", last_name=None, language_code="en"
        )
        rights = dict.fromkeys(("can_invite_users", "can_restrict_members"), True)
        return SimpleNamespace(status=status, user=user, is_member=False, **rights)


class _World:
    def __init__(self, bot: _Bot, timeouts: list) -> None:
        self.bot = bot
        self.timeouts = timeouts
        self.app = MagicMock()
        self.app.bot = bot
        self.app.bot_data = {}
        self.app.job_queue = None
        self.client: httpx.AsyncClient

    async def add(self, *rows) -> None:
        async with SessionLocal() as session:
            session.add_all(rows)
            await session.commit()

    async def link(self, user_id: int = JOINER) -> str:
        async with SessionLocal() as session:
            return await create_token(session, user_id, CHAT)

    async def waiting(self) -> dict[int, str]:
        async with SessionLocal() as session:
            return {p.user_id: p.kind for p in await waiting_people(session, [CHAT])}

    async def precheck(self, link: str, **extra) -> dict:
        body = {"token": link, "visitor_id": "new-visitor"} | extra
        return (await self.client.post("/api/verify/precheck", json=body)).json()

    async def submit(self, link: str, secret: str) -> dict:
        proof = compute_challenge_proof(secret, token=link, visitor_id="new-visitor")
        body = {
            "token": link, "visitor_id": "new-visitor", "device_type": "desktop",
            "typed_text": VERIFICATION_SENTENCE, "privacy_accepted": True,
            "keystrokes": [{"down": 10, "up": 20}], "env_flags": {},
            "challenge_proof": proof,
        }
        return (await self.client.post("/api/verify/submit", json=body)).json()

    async def tap(self, data: str, handler=None) -> None:
        query = MagicMock()
        query.data = data
        query.from_user = SimpleNamespace(
            id=ADMIN, username=None, first_name="Morgan", last_name=None
        )
        query.get_bot.return_value = self.bot
        query.answer = self.bot.answer_callback_query
        query.edit_message_text = self.bot.edit_message_text
        query.message.reply_text = self.bot.reply_text
        query.message.text = "card"
        query.message.chat.type = "private"
        update = MagicMock(callback_query=query)
        context = MagicMock(application=self.app, bot=self.bot)
        await (handler or handlers.on_callback)(update, context)

    async def command(self, handler, user_id: int) -> None:
        user = SimpleNamespace(id=user_id, username=None, first_name="Sam", last_name=None)
        update = MagicMock()
        update.effective_user = user
        update.effective_chat = SimpleNamespace(id=user_id, type="private")
        update.message.sender_chat = None
        update.message.is_topic_message = False
        update.message.reply_text = self.bot.reply_text
        await handler(update, MagicMock(application=self.app, bot=self.bot))

    async def settle(self) -> None:
        """Let the queued alerts go out, then check what the path did to the pool."""
        await sender.drain()
        assert self.timeouts == []
        assert self.bot.held == []


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    small = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'pool.db').as_posix()}",
        poolclass=AsyncAdaptedQueuePool, pool_size=1, max_overflow=0, pool_timeout=1,
    )
    async with small.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    pool = small.sync_engine.pool
    holders: dict[int, object] = {}
    event.listen(pool, "checkout", lambda _c, r, _p: holders.update({id(r): asyncio.current_task()}))
    event.listen(pool, "checkin", lambda _c, r: holders.pop(id(r), None))
    timeouts: list = []
    wait_for_one = pool._do_get

    def noting_timeouts():
        try:
            return wait_for_one()
        except PoolTimeoutError as exc:
            timeouts.append(exc)
            raise

    pool._do_get = noting_timeouts
    bot = _Bot(lambda: asyncio.current_task() in holders.values())
    made = _World(bot, timeouts)
    monkeypatch.setattr("singulr.api.verify.get_application", lambda: made.app)
    SessionLocal.configure(bind=small)
    from singulr.main import app

    try:
        await made.add(ChatRole(chat_id=CHAT, role="channel", title="Room", assigned_by=ADMIN))
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            made.client = client
            yield made
    finally:
        await sender.close()
        SessionLocal.configure(bind=engine)
        await small.dispose()


def _ban(user_id: int = 1, **extra) -> Ban:
    values = {"fingerprint_hash": hash_fingerprint("banned-visitor"), "channel_id": CHAT} | extra
    return Ban(telegram_user_id=user_id, **values)


def _profile(user_id: int, status: str, **extra) -> Profile:
    values = {
        "fingerprint_hash": hash_fingerprint(f"visitor-{user_id}"), "keystroke_profile": {},
        "ip_hash": "0x1", "device_type": "desktop",
    } | extra
    return Profile(telegram_user_id=user_id, channel_id=CHAT, status=status, **values)


def _engine_says(monkeypatch, decision: Decision) -> None:
    result = MatchResult(decision=decision, reason="test")
    monkeypatch.setattr("singulr.api.verify.check_known_bad", AsyncMock(return_value=result))


async def _checked(world: _World, monkeypatch, decision: Decision) -> dict:
    """One person opens the link and sends the form; the engine decides as told."""
    link = await world.link()
    first = await world.precheck(link)
    _engine_says(monkeypatch, decision)
    return await world.submit(link, first["challenge_secret"])


async def test_precheck_denial(world) -> None:
    await world.add(_ban(device_token_hash=hash_device_token(TOKEN)))

    body = await world.precheck(await world.link(), device_token=TOKEN)

    assert body == {"allowed": False, "reason": "unavailable"}
    await world.settle()
    assert "ban_chat_member" in world.bot.calls


async def test_used_link(world) -> None:
    link = await world.link()
    await world.add(_ban(user_id=JOINER))
    await world.precheck(link)

    body = await world.precheck(link)

    assert body["detail"]["code"] == "link_used"
    await world.settle()


@pytest.mark.parametrize(
    ("decision", "answer"),
    [
        (Decision.APPROVE, "approve"),
        (Decision.FLAG, "approve"),
        (Decision.PENDING, "pending"),
        (Decision.BLOCK, "block"),
    ],
)
async def test_submit_decisions(world, monkeypatch, decision, answer) -> None:
    body = await _checked(world, monkeypatch, decision)

    assert body == {"decision": answer}
    await world.settle()
    assert "send_message" in world.bot.calls


@pytest.mark.parametrize(
    "data",
    [
        f"approve_{CHAT}_{JOINER}",
        f"permit_{CHAT}_{JOINER}",
        f"letin_{CHAT}_{JOINER}",
        f"decline_{CHAT}_{JOINER}",
        f"deny_{CHAT}_{JOINER}",
        f"details_{CHAT}_{JOINER}",
        f"ban_{CHAT}_{JOINER}",
        f"ban_cat_spam_{CHAT}_{JOINER}",
        f"ban_sev_high_0_{CHAT}_{JOINER}",
        f"ban_cancel_{CHAT}",
    ],
)
async def test_admin_buttons(world, data) -> None:
    # A member who shares the joiner's device: a ban lists them for the admins.
    shared = {"device_token_hash": hash_device_token(TOKEN)}
    await world.add(_profile(JOINER, "held", **shared), _profile(MEMBER, "approved", **shared))

    await world.tap(data)

    await world.settle()
    assert "reply_text" in world.bot.calls


async def test_join_request_held_list_and_reminder(world) -> None:
    await world.add(_profile(MEMBER, "held"))
    request = MagicMock()
    request.chat.id = CHAT
    request.date = None
    request.from_user = SimpleNamespace(
        id=JOINER, username=None, first_name="Alex", last_name=None, language_code="en"
    )
    context = MagicMock(application=world.app, bot=world.bot)

    await handlers.on_join_request(MagicMock(chat_join_request=request), context)
    await world.command(handlers.held_command, ADMIN)
    await handlers.run_waiting_reminder(world.app)

    await world.settle()


def _change(old: str, new: str, user_id: int) -> MagicMock:
    change = MagicMock()
    change.chat.id = CHAT
    change.from_user.id = ADMIN
    user = SimpleNamespace(id=user_id, first_name="Alex", last_name=None, username=None)
    change.old_chat_member = SimpleNamespace(status=old, user=user, is_member=False)
    change.new_chat_member = SimpleNamespace(
        status=new, user=user, is_member=False, until_date=None
    )
    return MagicMock(chat_member=change)


@pytest.mark.parametrize(
    ("old", "new"),
    [("member", "kicked"), ("kicked", "left"), ("member", "left"), ("left", "member")],
)
async def test_changes_made_in_telegram(world, old, new) -> None:
    shared = {"device_token_hash": hash_device_token(TOKEN)}
    await world.add(
        _profile(JOINER, "approved", **shared), _profile(MEMBER, "approved", **shared),
        _ban(user_id=JOINER),
    ) if old == "kicked" else await world.add(
        _profile(JOINER, "approved", **shared), _profile(MEMBER, "approved", **shared)
    )
    context = MagicMock(application=world.app, bot=world.bot)

    await handlers.on_chat_member(_change(old, new, JOINER), context)

    await world.settle()


@pytest.mark.parametrize("button", ["apl_ok", "apl_no"])
async def test_appeal_and_its_buttons(world, button) -> None:
    await world.add(_ban(user_id=JOINER))
    await world.command(appeals.appeal_command, JOINER)
    await world.command(appeals.appeal_command, JOINER)
    async with SessionLocal() as session:
        appeal = await session.scalar(select(AppealRecord))

    await world.tap(f"{button}_{CHAT}_{appeal.id}", appeals.on_appeal_callback)
    await world.tap(f"{button}_{CHAT}_{appeal.id}", appeals.on_appeal_callback)

    await world.settle()


async def test_operator_appeal(world) -> None:
    await world.add(_ban(user_id=JOINER, channel_id=0))

    await world.command(appeals.appeal_command, JOINER)
    await world.command(appeals.appeal_command, JOINER)

    await world.settle()


@pytest.mark.parametrize(
    ("data", "handler"),
    [
        (f"chatsetup_channel_{CHAT}", chat_setup.on_chat_setup_callback),
        (f"chatsetup_channel_{GROUP}", chat_setup.on_chat_setup_callback),
        (f"chatsetup_ops_{GROUP}", chat_setup.on_chat_setup_callback),
        (f"chatattach_ops_{GROUP}_{CHAT}", chat_setup.on_chat_attach_callback),
    ],
)
async def test_setup_buttons(world, data, handler) -> None:
    await world.add(ChatRole(chat_id=GROUP, role="pending", title="Staff", assigned_by=ADMIN))

    await world.tap(data, handler)

    await world.settle()


@pytest.mark.parametrize(
    ("decision", "answer", "kind"),
    [
        (Decision.APPROVE, "pending", "held"),
        (Decision.PENDING, "pending", "held"),
        (Decision.BLOCK, "block", NOT_REMOVED),
    ],
)
async def test_a_failed_bot_action_loses_no_request(
    world, monkeypatch, decision, answer, kind
) -> None:
    action = AsyncMock(side_effect=RuntimeError("the database went away"))
    monkeypatch.setattr("singulr.api.verify.apply_verification_decision", action)

    body = await _checked(world, monkeypatch, decision)

    assert body == {"decision": answer}
    assert await world.waiting() == {JOINER: kind}
    await world.command(handlers.held_command, ADMIN)
    await world.settle()
    assert "send_message" in world.bot.calls
    await world.tap(f"decline_{CHAT}_{JOINER}")
    assert "decline_chat_join_request" in world.bot.calls


async def test_a_failed_bot_action_after_the_admission(world, monkeypatch) -> None:
    async def admit_then_fail(app, **kwargs):
        world.bot.members.add(kwargs["telegram_user_id"])
        raise RuntimeError("the log chat lookup failed")

    monkeypatch.setattr("singulr.api.verify.apply_verification_decision", admit_then_fail)

    body = await _checked(world, monkeypatch, Decision.APPROVE)

    assert body == {"decision": "approve"}
    assert await world.waiting() == {}


@pytest.mark.parametrize(
    ("failing", "decision", "answer", "kind"),
    [
        ("_store_profile", Decision.APPROVE, "pending", UNDECIDED),
        ("_store_profile", Decision.PENDING, "pending", UNDECIDED),
        ("persist_ban", Decision.BLOCK, "block", NOT_REMOVED),
    ],
)
async def test_a_failed_write_loses_no_request(
    world, monkeypatch, failing, decision, answer, kind
) -> None:
    broken = AsyncMock(side_effect=PoolTimeoutError("no connection"))
    monkeypatch.setattr(f"singulr.api.verify.{failing}", broken)

    body = await _checked(world, monkeypatch, decision)

    assert body == {"decision": answer}
    assert await world.waiting() == {JOINER: kind}


async def _refuse_writes(write: str) -> None:
    """Make the database itself refuse this write, so the session really rolls back."""
    async with SessionLocal() as session:
        await session.execute(
            text(
                f"CREATE TRIGGER refused BEFORE {write} "
                "BEGIN SELECT RAISE(ABORT, 'write refused'); END"
            )
        )
        await session.commit()


@pytest.mark.parametrize("table", ["ip_sessions", "typing_patterns"])
async def test_a_refused_attempt_write_leaves_the_link_unspent(
    world, monkeypatch, table
) -> None:
    link = await world.link()
    secret = (await world.precheck(link))["challenge_secret"]
    _engine_says(monkeypatch, Decision.APPROVE)
    # After the precheck, which writes to ip_sessions too.
    await _refuse_writes(f"INSERT ON {table}")
    # The page gets the server's error answer, not the exception.
    world.client._transport.raise_app_exceptions = False
    proof = compute_challenge_proof(secret, token=link, visitor_id="new-visitor")
    form = {
        "token": link, "visitor_id": "new-visitor", "device_type": "desktop",
        "typed_text": VERIFICATION_SENTENCE, "privacy_accepted": True,
        "keystrokes": [{"down": 10, "up": 20}], "env_flags": {},
        "challenge_proof": proof,
    }

    refused = await world.client.post("/api/verify/submit", json=form)

    # The page offers the form again on a server error.
    assert refused.status_code == 500
    async with SessionLocal() as session:
        assert await session.scalar(select(VerificationToken.used)) is False
        await session.execute(text("DROP TRIGGER refused"))
        await session.commit()
    assert await world.submit(link, secret) == {"decision": "approve"}


@pytest.mark.parametrize("decision", [Decision.APPROVE, Decision.PENDING])
async def test_a_refused_profile_write_still_lists_the_request(
    world, monkeypatch, decision
) -> None:
    await _refuse_writes("INSERT ON profiles")

    body = await _checked(world, monkeypatch, decision)

    assert body == {"decision": "pending"}
    assert await world.waiting() == {JOINER: UNDECIDED}


async def test_a_refused_withdrawal_still_lists_the_request(world, monkeypatch) -> None:
    await _refuse_writes("UPDATE OF status ON profiles")
    world.bot.fails["approve_chat_join_request"] = BadRequest("Not enough rights")

    body = await _checked(world, monkeypatch, Decision.APPROVE)

    assert body == {"decision": "pending"}
    await world.settle()
    assert await world.waiting() == {JOINER: UNDECIDED}


async def test_a_refused_identity_write_leaves_the_admission(
    world, monkeypatch, caplog
) -> None:
    publish = AsyncMock()
    monkeypatch.setattr("singulr.api.verify._chain.register_fingerprint", publish)
    await _refuse_writes("INSERT ON identities")

    body = await _checked(world, monkeypatch, Decision.APPROVE)

    assert body == {"decision": "approve"}
    await world.settle()
    assert JOINER in world.bot.members
    async with SessionLocal() as session:
        assert await session.scalar(select(Profile.status)) == "approved"
    assert await world.waiting() == {}
    publish.assert_awaited_once()
    assert f"Could not record the admission of user {JOINER}" in caplog.text


@pytest.mark.parametrize("step", ["precheck", "submit"])
async def test_a_refused_ban_write_keeps_the_request_and_offers_the_ban(
    world, monkeypatch, step
) -> None:
    await _refuse_writes("INSERT ON bans")

    if step == "precheck":
        _engine_says(monkeypatch, Decision.BLOCK)
        body = await world.precheck(await world.link())
        assert body == {"allowed": False, "reason": "unavailable"}
    else:
        body = await _checked(world, monkeypatch, Decision.BLOCK)
        assert body == {"decision": "block"}
    assert await world.waiting() == {JOINER: NOT_REMOVED}

    async with SessionLocal() as session:
        await session.execute(text("DROP TRIGGER refused"))
        await session.commit()
        [person] = await waiting_people(session, [CHAT])
    _, keyboard = await handlers._waiting_card(world.app, person)
    buttons = {b.text: b.callback_data for row in keyboard.inline_keyboard for b in row}
    await world.tap(buttons["Ban"])

    await world.settle()
    async with SessionLocal() as session:
        assert await session.scalar(select(Ban.telegram_user_id)) == JOINER
    assert "ban_chat_member" in world.bot.calls
    assert await world.waiting() == {}


async def test_a_flood_wait_on_removal_keeps_the_request(world, monkeypatch) -> None:
    world.bot.fails["ban_chat_member"] = RetryAfter(30)

    body = await _checked(world, monkeypatch, Decision.BLOCK)

    assert body == {"decision": "block"}
    await world.settle()
    assert await world.waiting() == {JOINER: NOT_REMOVED}


async def test_a_request_that_gets_no_connection_is_told_to_retry(world, monkeypatch) -> None:
    link = await world.link()
    monkeypatch.setattr("singulr.api.verify._BUSY_AFTER_SECONDS", 0.1)

    async with SessionLocal() as other:
        await other.connection()
        refused = await world.client.post(
            "/api/verify/precheck", json={"token": link, "visitor_id": "new-visitor"}
        )
    served = await world.precheck(link)

    assert (refused.status_code, refused.headers["retry-after"]) == (503, "5")
    assert served["allowed"] is True
    assert world.timeouts == []


def test_the_library_httpcore_looks_for_on_every_lock_is_declared() -> None:
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text("utf-8"))

    assert any(line.startswith("sniffio") for line in project["project"]["dependencies"])


async def test_a_refused_removal_on_deny_is_listed_until_a_second_tap(world) -> None:
    await world.add(_profile(JOINER, "held"))
    world.bot.fails["ban_chat_member"] = BadRequest("not enough rights")

    await world.tap(f"deny_{CHAT}_{JOINER}")
    assert await world.waiting() == {JOINER: NOT_REMOVED}
    await world.tap(f"deny_{CHAT}_{JOINER}")

    assert await world.waiting() == {}
    await world.settle()
