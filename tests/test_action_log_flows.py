"""The action log against what really happened, over a chat's whole life.

Every flow goes through the real application (`process_update`) and the real API. After each
one the chat's full ordered list of rows is compared with what the specification
(`tests/e2e/EXPECTATIONS.md`, "Action log" and "Operator dashboard") says happened.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport
from sqlalchemy import select, update
from telegram import Update
from telegram.request import HTTPXRequest

from singulr import db
from singulr.bot import dashboard, handlers, runtime
from singulr.config import get_settings
from singulr.main import app as web_app
from singulr.models import ActionLog, AppealRecord, Ban, ChatRole, WaitingPerson
from tests.verify_helpers import challenge_proof_for, drain_alerts

pytestmark = pytest.mark.usefixtures("app_db")

BOT = 123456
ADMIN = 4242
OPERATOR = 900
ADMIN_NAME = "Ada (@ada)"
ADMIN_KEY = "k9v2QmZr7TtLx4WcBn8PdHs3JfGy6AeU"

CHAT = -500
UPGRADED = -1009000500
STAFF = -100902
LOGS = -100903

CLEAN, LET_IN, TURNED_AWAY, EVADER, TG_BANNED, API_BANNED, NEIGHBOR = range(5001, 5008)

TITLES = {CHAT: "Harbor", UPGRADED: "Harbor", STAFF: "Staff", LOGS: "Ledger"}
ADDRESS = "203.0.113."

_BOT_RIGHTS = (
    "can_be_edited is_anonymous can_manage_chat can_delete_messages can_manage_video_chats "
    "can_restrict_members can_promote_members can_change_info can_invite_users "
    "can_post_stories can_edit_stories can_delete_stories"
).split()


def _user(user_id: int) -> dict:
    if user_id == BOT:
        return {"id": BOT, "is_bot": True, "first_name": "b", "username": "bot"}
    if user_id == ADMIN:
        return {"id": ADMIN, "is_bot": False, "first_name": "Ada", "username": "ada"}
    return {"id": user_id, "is_bot": False, "first_name": f"P{user_id}"}


def _chat(chat_id: int) -> dict:
    if chat_id > 0:
        return {"id": chat_id, "type": "private"}
    kind = "group" if chat_id == CHAT else "supergroup"
    return {"id": chat_id, "type": kind, "title": TITLES[chat_id]}


def _member(user_id: int, status: str) -> dict:
    member = {"status": status, "user": _user(user_id)}
    if status == "administrator":
        member.update(dict.fromkeys(_BOT_RIGHTS, True))
        member["is_anonymous"] = False
    elif status == "creator":
        member["is_anonymous"] = False
    elif status == "kicked":
        member["until_date"] = 0
    return member


class World:
    """Telegram as the bot sees it, the application, and the log we expect."""

    def __init__(self) -> None:
        self.app = None
        self.calls: list[tuple[str, dict]] = []
        self.files: list[bytes] = []
        self.status: dict[tuple[int, int], str] = {}
        # chat_member updates Telegram would send for what the bot itself did.
        self.echoes: list[tuple[int, int, str, str]] = []
        self.tokens: list[str] = []
        self.expected: list[tuple[str, int | None, str]] = []
        self.chat = CHAT
        self.next_id = 100

    # --- the fake Bot API ----------------------------------------------------------

    def _id(self) -> int:
        self.next_id += 1
        return self.next_id

    def of(self, chat_id: int, user_id: int) -> str:
        if (chat_id, user_id) in self.status:
            return self.status[chat_id, user_id]
        return "creator" if user_id == ADMIN else "left"

    def _set(self, chat_id: int, user_id: int, new: str) -> None:
        old = self.of(chat_id, user_id)
        self.status[chat_id, user_id] = new
        if old != new:
            self.echoes.append((chat_id, user_id, old, new))

    async def request(self, _request, url, method, request_data=None, **_kwargs):
        name = url.rsplit("/", 1)[1]
        data = dict(request_data.parameters) if request_data else {}
        self.calls.append((name, data))
        chat = data.get("chat_id")
        user = data.get("user_id")
        result: object = True
        if name == "getMe":
            result = _user(BOT)
        elif name == "getChatMember":
            result = _member(user, self.of(chat, user))
        elif name == "getChatAdministrators":
            result = [_member(ADMIN, "creator")]
            if self.of(chat, BOT) == "administrator":
                result.append(_member(BOT, "administrator"))
        elif name == "getChat":
            result = {
                **_chat(chat),
                "accent_color_id": 0,
                "max_reaction_count": 0,
                "accepted_gift_types": dict.fromkeys(
                    (
                        "unlimited_gifts limited_gifts unique_gifts premium_subscription "
                        "gifts_from_channels"
                    ).split(),
                    False,
                ),
            }
        elif name in ("sendMessage", "editMessageText"):
            message_id = data.get("message_id") or self._id()
            data["sent_id"] = message_id
            result = {"message_id": message_id, "date": 0, "chat": _chat(chat)}
        elif name == "sendDocument":
            self.files.extend(part[1] for part in request_data.multipart_data.values())
            result = {"message_id": self._id(), "date": 0, "chat": _chat(chat)}
        elif name == "createChatInviteLink":
            result = {
                "invite_link": "https://t.me/+fresh",
                "creator": _user(BOT),
                "creates_join_request": True,
                "is_primary": False,
                "is_revoked": False,
            }
        elif name == "approveChatJoinRequest":
            self._set(chat, user, "member")
        elif name == "banChatMember":
            self._set(chat, user, "kicked")
        elif name == "unbanChatMember":
            if self.of(chat, user) == "kicked":
                self._set(chat, user, "left")
        elif name == "leaveChat":
            self.status[chat, BOT] = "left"
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def made(self, method: str, chat_id: int | None = None) -> list[int]:
        """The users the bot really called `method` for."""
        return [
            data["user_id"]
            for name, data in self.calls
            if name == method and chat_id in (None, data["chat_id"])
        ]

    # --- updates ---------------------------------------------------------------------

    async def _deliver(self, body: dict) -> None:
        body["update_id"] = self._id()
        await self.app.process_update(Update.de_json(body, self.app.bot))
        await drain_alerts()

    async def flush(self) -> None:
        """Deliver the chat_member updates Telegram sends for the bot's own actions."""
        echoes, self.echoes = self.echoes, []
        for chat_id, user_id, old, new in echoes:
            await self.member_update(chat_id, user_id, old, new, by=BOT)

    async def member_update(self, chat_id: int, user_id: int, old: str, new: str, *, by: int) -> None:
        self.status[chat_id, user_id] = new
        kind = "my_chat_member" if user_id == BOT else "chat_member"
        await self._deliver(
            {
                kind: {
                    "chat": _chat(chat_id),
                    "from": _user(by),
                    "date": int(time.time()),
                    "old_chat_member": _member(user_id, old),
                    "new_chat_member": _member(user_id, new),
                }
            }
        )

    async def say(self, text: str, *, chat_id: int, user_id: int) -> None:
        await self._deliver(
            {
                "message": {
                    "message_id": self._id(),
                    "date": int(time.time()),
                    "chat": _chat(chat_id),
                    "from": _user(user_id),
                    "text": text,
                    "entities": [
                        {"type": "bot_command", "offset": 0, "length": len(text.split()[0])}
                    ],
                }
            }
        )

    async def press(
        self, data: str, *, user_id: int = ADMIN, chat_id: int | None = None, message_id: int = 5
    ) -> None:
        await self._deliver(
            {
                "callback_query": {
                    "id": "q",
                    "from": _user(user_id),
                    "chat_instance": "c",
                    "data": data,
                    "message": {
                        "message_id": message_id,
                        "date": int(time.time()),
                        "chat": _chat(chat_id or user_id),
                        "text": "card",
                    },
                }
            }
        )
        await self.flush()

    def button(self, label: str, ends: str = "") -> tuple[str, int, int]:
        """The newest button with this label: its data, the chat it is in and the message."""
        for name, data in reversed(self.calls):
            markup = data.get("reply_markup")
            if name not in ("sendMessage", "editMessageText") or not markup:
                continue
            markup = json.loads(markup) if isinstance(markup, str) else markup
            for row in markup.get("inline_keyboard", []):
                for button in row:
                    if button["text"] == label and button.get("callback_data", "").endswith(ends):
                        return button["callback_data"], data["chat_id"], data["sent_id"]
        raise AssertionError(f"no button {label!r} for {ends!r} was ever sent")

    async def tap(self, label: str, ends: str = "", *, user_id: int = ADMIN) -> str:
        data, chat_id, message_id = self.button(label, ends)
        await self.press(data, user_id=user_id, chat_id=chat_id, message_id=message_id)
        return data

    def texts(self, chat_id: int) -> list[str]:
        return [
            data["text"]
            for name, data in self.calls
            if name in ("sendMessage", "editMessageText") and data.get("chat_id") == chat_id
        ]

    # --- the verification page and the operator API ------------------------------------

    def _client(self, ip: str) -> httpx.AsyncClient:
        transport = ASGITransport(app=web_app, client=(ip, 4000))
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    async def ask_to_join(self, user_id: int, *, ago: int = 0) -> None:
        await self._deliver(
            {
                "chat_join_request": {
                    "chat": _chat(self.chat),
                    "from": _user(user_id),
                    "user_chat_id": user_id,
                    "date": int(time.time()) - ago,
                }
            }
        )
        await self.flush()

    async def verify(self, user_id: int, *, like: int | None = None, **flags) -> str:
        """Ask to join and go through the page; returns the decision the page was told.

        `like` sends the request from the address of that other account.
        """
        await self.ask_to_join(user_id)
        sent = json.dumps([d for n, d in self.calls if n == "sendMessage" and d["chat_id"] == user_id])
        token = re.findall(r"token=([A-Za-z0-9_\-.]+)", sent)[-1]
        self.tokens.append(token)
        visitor = f"visitor-{user_id}"
        async with self._client(f"{ADDRESS}{(like or user_id) - 4925}") as client:
            proof = await challenge_proof_for(client, token, visitor_id=visitor)
            response = await client.post(
                "/api/verify/submit",
                json={
                    "token": token,
                    "visitor_id": visitor,
                    "device_type": "mobile",
                    "device_token": f"device-{user_id}",
                    "privacy_accepted": True,
                    "env_flags": flags,
                    "challenge_proof": proof,
                },
            )
        assert response.status_code == 200, response.text
        await drain_alerts()
        await self.flush()
        return response.json()["decision"]

    async def api(self, path: str, **body) -> dict:
        async with self._client("127.0.0.1") as client:
            response = await client.post(path, json=body, headers={"x-admin-key": ADMIN_KEY})
        assert response.status_code == 200, response.text
        await drain_alerts()
        await self.flush()
        return response.json()

    # --- what is stored -----------------------------------------------------------------

    async def all(self, model) -> list:
        async with db.SessionLocal() as session:
            return list(await session.scalars(select(model)))

    async def log(self, chat_id: int | None = None) -> list[ActionLog]:
        """One chat's rows in the order they were written."""
        async with db.SessionLocal() as session:
            rows = await session.scalars(
                select(ActionLog)
                .where(ActionLog.channel_id == (chat_id or self.chat))
                .order_by(ActionLog.id)
            )
            return list(rows)

    def expect(self, action: str, subject: int | None = None, actor: str = "admin") -> None:
        self.expected.append((action, subject, actor))

    async def check_log(self) -> None:
        rows = await self.log()
        assert [(r.action, r.subject_id, r.actor_kind) for r in rows] == self.expected
        for row in rows:
            if row.actor_kind == "admin":
                assert (row.actor_id, row.actor_name) == (ADMIN, ADMIN_NAME), row.action
            elif row.actor_kind == "member":
                assert row.actor_id == row.subject_id, row.action
            if row.subject_id:
                assert row.subject_name == f"P{row.subject_id}", row.action

    # --- the flows ------------------------------------------------------------------------

    async def add_bot(self, chat_id: int) -> None:
        await self.member_update(chat_id, BOT, "left", "member", by=ADMIN)

    async def promote_and_protect(self) -> None:
        """Flow 1, first half: added as a member, promoted, Protect tapped."""
        await self.add_bot(self.chat)
        self.expect("bot_added")
        await self.member_update(self.chat, BOT, "member", "administrator", by=ADMIN)
        self.expect("rights_changed")
        await self.press(f"chatsetup_channel_{self.chat}")
        self.expect("protection_on")

    async def install(self) -> None:
        """Flow 1: protect the chat, give it an alerts and a log chat, save a level."""
        await self.promote_and_protect()
        for chat_id, role, action in (
            (STAFF, "ops", "alerts_chat_set"),
            (LOGS, "log", "log_chat_set"),
        ):
            # "a row about a chat with no role yet is filed under that chat itself"
            await self.add_bot(chat_id)
            await self.press(f"chatsetup_{role}_{chat_id}")
            self.expect(action)
        roles = {row.chat_id: (row.role, row.attached_channel_id) for row in await self.all(ChatRole)}
        assert roles == {CHAT: ("channel", None), STAFF: ("ops", CHAT), LOGS: ("log", CHAT)}
        await self.say("/security", chat_id=ADMIN, user_id=ADMIN)
        await self.tap("Balanced (recommended)")
        await self.tap("Keep my bans private")
        await self.tap("Continue")
        await self.tap("Continue")
        await self.tap("Confirm")
        self.expect("settings_changed")

    async def clean_join(self) -> None:
        """Flow 2."""
        assert await self.verify(CLEAN) == "approve"
        self.expect("admitted", CLEAN, "bot")
        assert self.of(self.chat, CLEAN) == "member"

    async def _held(self, user_id: int) -> None:
        assert await self.verify(user_id, webdriver=True, headless_ua=True) == "pending"
        self.expect("held", user_id, "bot")
        assert self.of(self.chat, user_id) == "left"

    async def held_then_decided(self) -> None:
        """Flow 3."""
        await self._held(LET_IN)
        await self.tap("Approve", f"_{LET_IN}")
        self.expect("approved", LET_IN)
        assert self.of(self.chat, LET_IN) == "member"
        # A card with Decline comes from /held, for a request that arrived while the bot
        # was not running: held "for any cause".
        await self.ask_to_join(TURNED_AWAY, ago=3600)
        self.expect("held", TURNED_AWAY, "bot")
        await self.say("/held", chat_id=STAFF, user_id=ADMIN)
        await self.tap("Decline", f"_{TURNED_AWAY}")
        self.expect("declined", TURNED_AWAY)
        assert TURNED_AWAY in self.made("declineChatJoinRequest", self.chat)

    async def deny_and_categorise(self) -> None:
        """Flow 4."""
        await self._held(EVADER)
        card = await self.tap("Deny & Ban", f"_{EVADER}")
        self.expect("banned", EVADER)
        assert self.of(self.chat, EVADER) == "kicked"
        # "Choosing a category for a ban that already exists writes no row."
        await self.press(f"ban_{self.chat}_{EVADER}", chat_id=STAFF)
        await self.press(f"ban_cat_spam_{self.chat}_{EVADER}", chat_id=STAFF)
        await self.press(f"ban_sev_high_0_{self.chat}_{EVADER}", chat_id=STAFF)
        # "A tap to ban someone who is already banned in this chat writes no row."
        await self.press(card, chat_id=STAFF)
        refusal = f"Already done: user {EVADER} is already banned."
        assert self.texts(STAFF).count(refusal) == 3  # Ban, severity, Deny & Ban
        await self.check_log()

    async def flagged_join(self) -> None:
        """A stranger on the banned person's address is let in with a note (rule R5)."""
        assert await self.verify(NEIGHBOR, like=EVADER) == "approve"
        self.expect("flagged", NEIGHBOR, "bot")

    async def _appeal(self) -> None:
        await self.say("/appeal", chat_id=EVADER, user_id=EVADER)

    async def rejoin_and_appeals(self) -> None:
        """Flow 5."""
        await self.ask_to_join(EVADER)
        self.expect("denied", EVADER, "bot")
        await self._appeal()
        self.expect("appeal_filed", EVADER, "member")
        # Asking again while one is open: nothing new happens.
        await self._appeal()
        await self.tap("Keep ban")
        self.expect("appeal_refused", EVADER)
        # Time passes: the cooldown of the refused appeal runs out.
        async with db.SessionLocal() as session:
            await session.execute(
                update(AppealRecord).values(created_at=datetime.now(UTC) - timedelta(days=400))
            )
            await session.commit()
        await self._appeal()
        self.expect("appeal_filed", EVADER, "member")
        await self.tap("Unban")
        self.expect("unbanned", EVADER)
        assert self.of(self.chat, EVADER) == "left"

    async def telegram_ban_and_unban(self) -> None:
        """Flow 6: by hand, in Telegram."""
        assert await self.verify(TG_BANNED) == "approve"
        self.expect("admitted", TG_BANNED, "bot")
        await self.member_update(self.chat, TG_BANNED, "member", "kicked", by=ADMIN)
        self.expect("banned", TG_BANNED)
        # The category of a ban learned from Telegram: the ban already has its row.
        await self.press(f"ban_sev_high_0_{self.chat}_{TG_BANNED}", chat_id=STAFF)
        assert any("permanently banned" in said for said in self.texts(STAFF))
        await self.member_update(self.chat, TG_BANNED, "kicked", "left", by=ADMIN)
        self.expect("unbanned", TG_BANNED)
        await self.flush()

    async def operator_ban_and_unban(self) -> None:
        """Flow 7."""
        assert await self.verify(API_BANNED) == "approve"
        self.expect("admitted", API_BANNED, "bot")
        await self.api(
            "/api/internal/ban",
            telegram_user_id=API_BANNED,
            channel_id=self.chat,
            reason=f"raid from {ADDRESS}99 device {'a1' * 32}",
        )
        self.expect("banned", API_BANNED, "operator")
        await self.api("/api/admin/unban", telegram_user_id=API_BANNED)
        self.expect("unbanned", API_BANNED, "operator")

    async def upgrade(self) -> None:
        """Flow 8."""
        before = len(await self.log(CHAT))
        for chat_id, field, other in (
            (CHAT, "migrate_to_chat_id", UPGRADED),
            (UPGRADED, "migrate_from_chat_id", CHAT),
        ):
            await self._deliver(
                {
                    "message": {
                        "message_id": self._id(),
                        "date": int(time.time()),
                        "chat": _chat(chat_id),
                        "from": _user(ADMIN),
                        field: other,
                    }
                }
            )
        for (chat_id, user_id), status in list(self.status.items()):
            if chat_id == CHAT:
                self.status[UPGRADED, user_id] = status
        self.chat = UPGRADED
        self.expect("chat_moved", None, "bot")
        assert await self.log(CHAT) == [], "rows left under the old id"
        assert len(await self.log()) == before + 1

    async def remove_bot(self) -> None:
        """Flow 9, first half."""
        await self.member_update(self.chat, BOT, "administrator", "left", by=ADMIN)
        self.expect("bot_removed")

    async def reinstall_and_remove_setup(self) -> None:
        """Flow 9, second half: protect it again, then remove the set-up from /setup."""
        await self.promote_and_protect()
        await self.say("/setup", chat_id=ADMIN, user_id=ADMIN)
        await self.press(f"setup_rm_{self.chat}")
        await self.press(f"setup_rm_ok_{self.chat}")
        self.expect("setup_removed")
        assert self.of(self.chat, BOT) == "left", "the bot did not leave"
        # Telegram then reports that the bot left: "or left it".
        await self.member_update(self.chat, BOT, "administrator", "left", by=BOT)
        self.expect("bot_removed", None, "bot")

    async def whole_life(self) -> None:
        await self.install()
        await self.clean_join()
        await self.held_then_decided()
        await self.deny_and_categorise()
        await self.flagged_join()
        await self.rejoin_and_appeals()
        await self.telegram_ban_and_unban()
        await self.operator_ban_and_unban()
        await self.upgrade()


@pytest_asyncio.fixture
async def world(app_db, monkeypatch: pytest.MonkeyPatch):
    it = World()

    async def fake(request, url, method, request_data=None, **kwargs):
        return await it.request(request, url, method, request_data)

    monkeypatch.setattr(HTTPXRequest, "do_request", fake)
    monkeypatch.setenv("BOT_TOKEN", f"{BOT}:" + "A" * 35)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", str(OPERATOR))
    for name in ("CHANNEL_ID", "ADMIN_OPS_CHAT_ID", "LOG_CHANNEL_ID", "TRUSTED_CHANNEL_IDS"):
        monkeypatch.setenv(name, "" if name == "TRUSTED_CHANNEL_IDS" else "0")
    get_settings.cache_clear()
    it.app = handlers.build_bot_application()
    await it.app.initialize()
    previous = runtime.get_application()
    runtime.set_application(it.app)
    yield it
    await drain_alerts()
    runtime.set_application(previous)
    await it.app.shutdown()


# --- one flow at a time ---------------------------------------------------------


async def test_install(world: World) -> None:
    await world.install()
    await world.check_log()
    for chat_id in (STAFF, LOGS):
        assert [r.action for r in await world.log(chat_id)] == ["bot_added"]


async def test_clean_join_and_two_held(world: World) -> None:
    await world.install()
    await world.clean_join()
    await world.held_then_decided()
    await world.check_log()


async def test_deny_category_and_second_deny(world: World) -> None:
    await world.install()
    await world.deny_and_categorise()


async def test_banned_person_rejoins_and_appeals(world: World) -> None:
    await world.install()
    await world.deny_and_categorise()
    await world.flagged_join()
    await world.rejoin_and_appeals()
    await world.check_log()


async def test_telegram_ban_and_unban(world: World) -> None:
    await world.install()
    await world.telegram_ban_and_unban()
    await world.check_log()


async def test_operator_ban_and_unban(world: World) -> None:
    await world.install()
    await world.operator_ban_and_unban()
    await world.check_log()
    for row in await world.log():
        assert ADDRESS not in row.reason and "a1" * 32 not in row.reason


async def test_upgrade_keeps_one_history(world: World) -> None:
    await world.install()
    await world.clean_join()
    await world.upgrade()
    await world.check_log()


async def test_removal_and_set_up_removal(world: World) -> None:
    await world.install()
    await world.remove_bot()
    await world.check_log()
    await world.reinstall_and_remove_setup()
    await world.check_log()


# --- the whole life -------------------------------------------------------------


async def test_counts_reconcile_over_a_whole_life(world: World) -> None:
    await world.whole_life()
    await world.check_log()
    rows = await world.log()
    count = {}
    for row in rows:
        count[row.action] = count.get(row.action, 0) + 1
    bans = [ban for ban in await world.all(Ban) if ban.channel_id == world.chat]
    assert count["banned"] == len(bans) == 3
    assert count["unbanned"] == len([ban for ban in bans if ban.status != "active"]) == 3
    approvals = world.made("approveChatJoinRequest")
    let_in = [r for r in rows if r.action in ("admitted", "flagged", "approved")]
    assert [r.subject_id for r in let_in] == approvals
    # A decline that is part of a ban belongs to the "banned" row, not to one of its own.
    refused = [r.subject_id for r in rows if r.action in ("declined", "denied")]
    assert world.made("declineChatJoinRequest") == [TURNED_AWAY, EVADER, EVADER, TG_BANNED]
    assert refused == [TURNED_AWAY, EVADER]
    # The second is the category tap on the Telegram ban, which carries the removal out again.
    assert world.made("banChatMember") == [EVADER, TG_BANNED]
    assert await world.all(WaitingPerson) == []
    # Rows of the other chats: only the ones written before they had a role.
    others = [r for r in await world.all(ActionLog) if r.channel_id != world.chat]
    assert [(r.action, r.channel_id) for r in others] == [
        ("bot_added", STAFF),
        ("bot_added", LOGS),
    ]


def _lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if re.match(r"\d{1,2} [A-Z][a-z]{2} .* · ", line)]


def _told(line: str) -> tuple[str, int | None, str]:
    """(label, person's id, actor) of one action line."""
    parts = line.split(" · ")
    person = re.search(r"\[(\d+)\]$", parts[2])
    actor = parts[3] if person else parts[2]
    return parts[1], int(person[1]) if person else None, actor


def _should_tell(row: ActionLog) -> tuple[str, int | None, str]:
    actor = f"by {ADMIN_NAME}" if row.actor_kind == "admin" else f"by the {row.actor_kind}"
    return dashboard._LABELS[row.action], row.subject_id, actor


async def _snapshot() -> dict:
    async with db.engine.connect() as connection:
        return {
            table.name: sorted(repr(tuple(row)) for row in await connection.execute(table.select()))
            for table in db.Base.metadata.sorted_tables
        }


async def _read_dashboard(world: World) -> tuple[list[str], list[str], list[list[str]], list[str]]:
    """Open every screen of the protected chat: latest lines, log lines, CSV rows, all text."""
    seen = len(world.texts(OPERATOR))
    await world.say("/dashboard", chat_id=OPERATOR, user_id=OPERATOR)
    await world.press(f"dash_chat:{world.chat}", user_id=OPERATOR)
    latest = _lines(world.texts(OPERATOR)[-1])
    await world.press(f"dash_log:{world.chat}:1", user_id=OPERATOR)
    pages = [world.texts(OPERATOR)[-1]]
    total = int(re.search(r"Page 1 of (\d+)", pages[0])[1])
    for page in range(2, total + 1):
        await world.press(f"dash_log:{world.chat}:{page}", user_id=OPERATOR)
        pages.append(world.texts(OPERATOR)[-1])
    await world.press(f"dash_file:{world.chat}", user_id=OPERATOR)
    file = world.files[-1].decode("utf-8-sig")
    table = list(csv.reader(io.StringIO(file)))[1:]
    log = [line for page in pages for line in _lines(page)]
    # The other screens: the list again, and the alerts and log chats with their own rows.
    await world.press("dash_home:1", user_id=OPERATOR)
    for chat_id in (STAFF, LOGS):
        if not await world.log(chat_id):
            continue
        own = [_should_tell(row) for row in (await world.log(chat_id))[::-1]]
        for data in (f"dash_chat:{chat_id}", f"dash_log:{chat_id}:1"):
            await world.press(data, user_id=OPERATOR)
            assert [_told(line) for line in _lines(world.texts(OPERATOR)[-1])] == own
        await world.press(f"dash_file:{chat_id}", user_id=OPERATOR)
        rows = list(csv.reader(io.StringIO(world.files[-1].decode("utf-8-sig"))))[1:]
        assert [(row[1], row[2]) for row in rows] == [
            (row.action, str(chat_id)) for row in (await world.log(chat_id))[::-1]
        ]
    return latest, log, table, [*world.texts(OPERATOR)[seen:], file]


def _assert_private(world: World, texts: list[str]) -> None:
    assert world.tokens
    for text in texts:
        assert ADDRESS not in text, text
        assert not re.search(r"[0-9a-fA-F]{64}", text), text
        assert not any(token in text for token in world.tokens), text


async def _assert_dashboard_tells_the_log(world: World) -> None:
    before = await _snapshot()
    latest, log, table, texts = await _read_dashboard(world)
    assert await _snapshot() == before, "a dashboard screen wrote something"
    rows = (await world.log())[::-1]
    wanted = [_should_tell(row) for row in rows]
    assert [_told(line) for line in latest] == wanted[:10]
    assert [_told(line) for line in log] == wanted
    assert [(r[1], int(r[5]) if r[5] else None, r[6]) for r in table] == [
        (row.action, row.subject_id, row.actor_kind) for row in rows
    ]
    assert {r[2] for r in table} == {str(world.chat)}
    _assert_private(world, texts + [row.reason for row in rows])


async def test_the_dashboard_tells_the_same_story(world: World) -> None:
    await world.whole_life()
    await _assert_dashboard_tells_the_log(world)
    home = next(t for t in reversed(world.texts(OPERATOR)) if t.startswith("📊 Singulr dashboard"))
    assert "• Harbor · bot is in the chat · latest action" in home, home
    assert "• Staff (alerts or log chat) · latest action" in home, home


async def test_the_dashboard_after_the_chat_is_gone(world: World) -> None:
    await world.whole_life()
    await world.remove_bot()
    await world.reinstall_and_remove_setup()
    await world.check_log()
    await _assert_dashboard_tells_the_log(world)


async def test_rows_that_share_one_time_keep_their_order(world: World) -> None:
    await world.whole_life()
    async with db.SessionLocal() as session:
        await session.execute(update(ActionLog).values(at=datetime.now(UTC)))
        await session.commit()
    await _assert_dashboard_tells_the_log(world)
