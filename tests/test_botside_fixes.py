"""Telegram-side behaviour of the join-verification bot, against a mocked Bot API."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from telegram import User
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, Forbidden, TimedOut

from singulr.bot.handlers import apply_verification_decision, on_callback, on_join_request
from singulr.config import get_settings
from singulr.copy.member import ADMIN_APPROVED_DM, ADMIT_FAILED_DM, PASSED_DM
from singulr.models import Ban, IPSession, Profile
from singulr.services import join_velocity
from singulr.services.bans import record_ban
from singulr.services.reverification import STATUS_APPROVED, STATUS_HELD
from singulr.services.telegram_actions import grant_access, notify_user_result, send_verification_dm
from singulr.services.tokens import TokenRateLimitError, create_token, validate_token
from tests.verify_helpers import drain_alerts

CHANNEL = -1001111
OPS = -1002222
LOG = -1003333
USER = 6001
HOSTILE = ("crypto_news *x* [y](z) <b> & ` " * 12)[:255]


@pytest.fixture
def bot_db(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
    """Point the bot at the in-memory database and at known alerts and log chats."""

    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr("singulr.db.SessionLocal", factory)
    monkeypatch.setattr("singulr.bot.handlers.SessionLocal", factory)
    chain = MagicMock(record_ban=AsyncMock(return_value=None))
    monkeypatch.setattr("singulr.services.bans._chain", chain)
    monkeypatch.setenv("CHANNEL_ID", str(CHANNEL))
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(OPS))
    monkeypatch.setenv("LOG_CHANNEL_ID", str(LOG))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://singulr.example")
    monkeypatch.setenv("JOIN_BURST_THRESHOLD", "10")
    monkeypatch.setenv("JOIN_BURST_WINDOW_SECONDS", "300")
    get_settings.cache_clear()
    yield db_session
    get_settings.cache_clear()


def _app(chat_type: str = ChatType.SUPERGROUP, title: str = "Test") -> MagicMock:
    app = MagicMock()
    app.bot.send_message = AsyncMock()
    app.bot.get_chat = AsyncMock(
        return_value=MagicMock(type=chat_type, title=title, username="crypto_news")
    )
    # The bot is in the chat; everyone else has not joined until approved.
    joined: set[int] = set()

    def member(chat_id, user_id):
        status = ChatMemberStatus.MEMBER if user_id in joined else ChatMemberStatus.LEFT
        if user_id == app.bot.id:
            status = ChatMemberStatus.ADMINISTRATOR
        return MagicMock(status=status, is_member=False)

    async def approve(**kwargs):
        joined.add(kwargs["user_id"])

    app.bot.get_chat_member = AsyncMock(side_effect=member)
    app.bot.get_user_profile_photos = AsyncMock(return_value=MagicMock(total_count=0))
    app.bot.approve_chat_join_request = AsyncMock(side_effect=approve)
    app.bot.restrict_chat_member = AsyncMock()
    app.bot.decline_chat_join_request = AsyncMock()
    app.bot.ban_chat_member = AsyncMock()
    return app


def _sent(app: MagicMock, chat_id: int) -> list[dict]:
    return [c.kwargs for c in app.bot.send_message.await_args_list if c.kwargs["chat_id"] == chat_id]


def _buttons(message: dict) -> list[str]:
    markup = message.get("reply_markup")
    return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else []


def _join_update(user_id: int = USER, chat_type: str = ChatType.SUPERGROUP, **user_fields):
    user = User(id=user_id, is_bot=False, **({"first_name": "Joiner"} | user_fields))
    request = MagicMock(from_user=user)
    request.chat.id = CHANNEL
    request.chat.type = chat_type
    return MagicMock(chat_join_request=request)


def _admin_callback(data: str) -> MagicMock:
    query = MagicMock(data=data)
    query.answer = AsyncMock()
    query.from_user.id = 1
    query.from_user.first_name = "Ada"
    query.from_user.last_name = query.from_user.username = None
    query.get_bot.return_value.get_chat_member = AsyncMock(
        return_value=MagicMock(status="administrator")
    )
    query.message.reply_text = AsyncMock()
    return MagicMock(callback_query=query)


async def _decide(app: MagicMock, decision: str, **kwargs) -> str:
    return await apply_verification_decision(
        app, decision=decision, telegram_user_id=USER, channel_id=CHANNEL, **kwargs
    )


class _TagBalance(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        assert tag in {"a", "b"}, f"unexpected tag {tag}"
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        assert self.stack and self.stack.pop() == tag, f"unbalanced </{tag}>"


def _assert_deliverable(message: dict) -> None:
    """Telegram accepts the text: within the limit and, for HTML, no broken entities."""
    text = message["text"]
    assert len(text) <= 4096
    mode = message.get("parse_mode")
    assert mode in (None, "HTML")
    if mode is None:
        return
    checker = _TagBalance()
    checker.feed(text)
    checker.close()
    assert not checker.stack
    bare = re.sub(r'<a href="[^"<>]*">|</a>|</?b>', "", text)
    assert "<" not in bare and ">" not in bare
    assert not re.search(r"&(?!(amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);)", text)


# Denied DM timing


@pytest.mark.asyncio
async def test_denied_dm_is_sent_before_the_request_is_declined(bot_db: AsyncSession) -> None:
    app = _app()
    order: list[str] = []

    async def send(**kwargs) -> None:
        if kwargs["chat_id"] == USER:
            order.append("dm")

    async def decline(**_kwargs) -> None:
        order.append("decline")

    app.bot.send_message = AsyncMock(side_effect=send)
    app.bot.decline_chat_join_request = AsyncMock(side_effect=decline)

    await _decide(app, "block", reason="Known banned user ID")

    await drain_alerts()
    assert order == ["dm", "decline"]
    app.bot.ban_chat_member.assert_awaited_once()


# One note when the alerts chat is the log chat


@pytest.mark.asyncio
async def test_flag_posts_one_message_when_alerts_and_log_share_a_chat(
    bot_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(LOG))
    get_settings.cache_clear()
    app = _app()

    await _decide(app, "flag", reason="Elevated risk", risk_factors=["ip_hash_match"])

    await drain_alerts()
    [note] = _sent(app, LOG)
    assert "ELEVATED RISK" in note["text"]
    assert f"ban_{CHANNEL}_{USER}" in _buttons(note)


@pytest.mark.asyncio
async def test_approve_still_logs_when_alerts_and_log_share_a_chat(
    bot_db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ADMIN_OPS_CHAT_ID", str(LOG))
    get_settings.cache_clear()
    app = _app()

    await _decide(app, "approve")

    await drain_alerts()
    [line] = _sent(app, LOG)
    assert "VERIFIED" in line["text"]


# 1. Restrictions


@pytest.mark.asyncio
async def test_grant_access_leaves_a_restriction_as_it_is() -> None:
    app = _app()
    app.bot.get_chat_member = AsyncMock(
        return_value=MagicMock(status=ChatMemberStatus.RESTRICTED, is_member=True)
    )

    await grant_access(app, CHANNEL, USER)

    app.bot.restrict_chat_member.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", [ChatType.CHANNEL, ChatType.SUPERGROUP])
async def test_join_request_restricts_nobody(bot_db: AsyncSession, chat_type: str) -> None:
    app = _app(chat_type)

    await on_join_request(_join_update(chat_type=chat_type), MagicMock(application=app))

    app.bot.restrict_chat_member.assert_not_awaited()


# 2. Message formatting


@pytest.mark.asyncio
async def test_verify_link_dm_survives_hostile_title() -> None:
    app = _app()

    await send_verification_dm(app, USER, "https://singulr.example/verify?token=a_b&x=1", HOSTILE)

    message = _sent(app, USER)[0]
    _assert_deliverable(message)
    assert message["parse_mode"] == "HTML"
    assert "<b>crypto_news *x* [y](z) &lt;b&gt; &amp; `" in message["text"]
    assert '<a href="https://singulr.example/verify?token=a_b&amp;x=1">' in message["text"]
    assert "**" not in message["text"].split("<b>")[0]


@pytest.mark.asyncio
async def test_admitted_dm_is_well_formed() -> None:
    app = _app(title=HOSTILE)

    await notify_user_result(app, USER, approved=True, channel_id=CHANNEL)

    message = _sent(app, USER)[0]
    _assert_deliverable(message)
    assert message["text"] == "verified"
    assert message["reply_markup"].inline_keyboard[0][0].url == "https://t.me/crypto_news"


@pytest.mark.asyncio
async def test_admin_notes_survive_hostile_names(bot_db: AsyncSession) -> None:
    app = _app(title=HOSTILE)

    async def refuse_user_dms(**kwargs) -> None:
        if kwargs["chat_id"] == USER:
            raise Forbidden("blocked")

    app.bot.send_message.side_effect = refuse_user_dms
    update = _join_update(first_name=HOSTILE[:64], last_name="<a>&_*", username="a_b_c")

    await on_join_request(update, MagicMock(application=app))
    await _decide(app, "flag", reason=HOSTILE, risk_factors=["ip_velocity"])

    await drain_alerts()
    notes = _sent(app, OPS)
    assert len(notes) == 2
    for note in notes:
        _assert_deliverable(note)
        assert note.get("parse_mode") is None


# 3. Verify-link DM failure


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [BadRequest("can't parse entities"), Forbidden("no"), TimedOut()])
async def test_link_dm_failure_alerts_admins_once(bot_db: AsyncSession, error: Exception) -> None:
    app = _app()

    async def refuse_user_dms(**kwargs) -> None:
        if kwargs["chat_id"] == USER:
            raise error

    app.bot.send_message.side_effect = refuse_user_dms
    update = _join_update(first_name="Ada", last_name="Lovelace", username="ada_l")

    await on_join_request(update, MagicMock(application=app))

    await drain_alerts()
    (alert,) = _sent(app, OPS)
    assert "Ada Lovelace" in alert["text"]
    assert "@ada_l" in alert["text"]
    assert str(USER) in alert["text"]
    assert "waiting" in alert["text"]
    assert "approve" in alert["text"].lower()
    assert "by hand" in alert["text"]


# 4. flag admits


@pytest.mark.asyncio
async def test_flag_admits_and_sends_one_note(bot_db: AsyncSession) -> None:
    app = _app()

    result = await _decide(app, "flag", reason="Elevated risk", risk_factors=["ip_velocity"])

    await drain_alerts()
    assert result == "flag"
    app.bot.approve_chat_join_request.assert_awaited_once()
    assert _sent(app, USER)[0]["text"] == "verified"
    (note,) = _sent(app, OPS)
    assert "Elevated risk" in note["text"]
    assert "verified from this IP" in note["text"] or "Ip velocity" in note["text"]
    assert _buttons(note) == [f"ban_{CHANNEL}_{USER}", f"details_{CHANNEL}_{USER}"]
    (audit,) = _sent(app, LOG)
    assert _buttons(audit) == []


@pytest.mark.asyncio
async def test_flag_admission_failure_is_pending(bot_db: AsyncSession) -> None:
    app = _app()
    app.bot.approve_chat_join_request.side_effect = BadRequest("Not enough rights")

    result = await _decide(app, "flag", reason="Elevated risk")

    await drain_alerts()
    assert result == "pending"
    (alert,) = _sent(app, OPS)
    assert "COULD NOT ADMIT" in alert["text"]
    assert _buttons(alert) == [f"permit_{CHANNEL}_{USER}"]


# 5. Approvals do not page the admins


@pytest.mark.asyncio
async def test_approve_posts_to_log_chat_only(bot_db: AsyncSession) -> None:
    app = _app()

    assert await _decide(app, "approve") == "approve"
    await drain_alerts()

    assert _sent(app, OPS) == []
    (audit,) = _sent(app, LOG)
    assert "VERIFIED" in audit["text"]


# 6. Result DM timing


def _call_log(app: MagicMock) -> list[str]:
    log: list[str] = []

    async def send(**kwargs) -> None:
        if kwargs["chat_id"] == USER:
            early = kwargs["text"].startswith((PASSED_DM, ADMIN_APPROVED_DM))
            log.append("told" if early else kwargs["text"])

    join = app.bot.approve_chat_join_request.side_effect

    async def approve(**kwargs) -> None:
        log.append("approve")
        await join(**kwargs)

    app.bot.send_message.side_effect = send
    app.bot.approve_chat_join_request.side_effect = approve
    return log


async def _record_of_user(session: AsyncSession) -> None:
    """The user opened the verification page for this chat."""
    session.add(
        IPSession(ip_hash="0x1", telegram_user_id=USER, channel_id=CHANNEL, action="opened")
    )
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["approve", "flag", "approve_", "permit_"])
async def test_admitted_dm_is_sent_before_approving(bot_db: AsyncSession, path: str) -> None:
    await _record_of_user(bot_db)
    await drain_alerts()
    app = _app()
    log = _call_log(app)

    if path.endswith("_"):
        await on_callback(
            _admin_callback(f"{path}{CHANNEL}_{USER}"), MagicMock(application=app)
        )
    else:
        await _decide(app, path)

    await drain_alerts()
    # Told while Telegram still delivers, and nothing after the approval.
    assert log == ["told", "approve"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["approve", "permit_"])
async def test_failed_admission_corrects_the_dm(bot_db: AsyncSession, path: str) -> None:
    await _record_of_user(bot_db)
    await drain_alerts()
    app = _app()
    log = _call_log(app)
    app.bot.approve_chat_join_request.side_effect = BadRequest("Not enough rights")

    if path.endswith("_"):
        await on_callback(
            _admin_callback(f"{path}{CHANNEL}_{USER}"), MagicMock(application=app)
        )
    else:
        await _decide(app, path)

    await drain_alerts()
    assert log == ["told", ADMIT_FAILED_DM]


# 7. Held users keep their evidence


async def _hold(session: AsyncSession) -> None:
    session.add(
        Profile(
            telegram_user_id=USER,
            channel_id=CHANNEL,
            fingerprint_hash="0x" + "a1" * 32,
            device_token_hash="0x" + "b2" * 32,
            ip_hash="0x" + "c3" * 32,
            keystroke_profile={"rhythm": [1.0]},
            device_type="desktop",
            status=STATUS_HELD,
        )
    )
    await session.commit()


async def _status(session: AsyncSession) -> str:
    return await session.scalar(select(Profile.status).where(Profile.telegram_user_id == USER))


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["approve_", "permit_"])
async def test_approving_a_held_user_approves_their_profile(
    bot_db: AsyncSession, prefix: str
) -> None:
    await _hold(bot_db)

    await on_callback(
        _admin_callback(f"{prefix}{CHANNEL}_{USER}"), MagicMock(application=_app())
    )

    assert await _status(bot_db) == STATUS_APPROVED


@pytest.mark.asyncio
async def test_failed_admission_keeps_the_user_held(bot_db: AsyncSession) -> None:
    await _hold(bot_db)
    app = _app()
    app.bot.approve_chat_join_request.side_effect = BadRequest("Not enough rights")

    await on_callback(_admin_callback(f"permit_{CHANNEL}_{USER}"), MagicMock(application=app))

    assert await _status(bot_db) == STATUS_HELD


@pytest.mark.asyncio
async def test_denying_a_held_user_bans_their_evidence(bot_db: AsyncSession) -> None:
    await _hold(bot_db)

    await on_callback(_admin_callback(f"deny_{CHANNEL}_{USER}"), MagicMock(application=_app()))

    ban = await bot_db.scalar(select(Ban).where(Ban.telegram_user_id == USER))
    assert ban.fingerprint_hash == "0x" + "a1" * 32
    assert ban.device_token_hash == "0x" + "b2" * 32
    assert ban.ip_hash == "0x" + "c3" * 32


# 8. A ban always bans the account


@pytest.mark.asyncio
@pytest.mark.parametrize("with_profile", [False, True])
async def test_second_account_on_a_banned_fingerprint_gets_its_own_ban(
    bot_db: AsyncSession, with_profile: bool
) -> None:
    fingerprint = "0x" + "d4" * 32
    await record_ban(bot_db, telegram_user_id=1, channel_id=CHANNEL, fingerprint_hash=fingerprint)
    if with_profile:
        bot_db.add(
            Profile(
                telegram_user_id=2,
                fingerprint_hash=fingerprint,
                keystroke_profile={},
                device_type="desktop",
            )
        )
        await bot_db.commit()

    await record_ban(bot_db, telegram_user_id=2, channel_id=CHANNEL, fingerprint_hash=fingerprint)
    await record_ban(bot_db, telegram_user_id=2, channel_id=CHANNEL, fingerprint_hash=fingerprint)

    for user_id in (1, 2):
        rows = (
            await bot_db.scalars(
                select(Ban).where(Ban.telegram_user_id == user_id, Ban.status == "active")
            )
        ).all()
        assert len(rows) == 1
    first = await bot_db.scalar(select(Ban).where(Ban.fingerprint_hash == fingerprint))
    assert first.telegram_user_id == 1


# 9. Links


@pytest.mark.asyncio
async def test_new_link_keeps_the_other_chats_link(db_session: AsyncSession) -> None:
    first = await create_token(db_session, USER, channel_id=1)
    other = await create_token(db_session, USER, channel_id=2)
    second = await create_token(db_session, USER, channel_id=1)

    assert await validate_token(db_session, first) is None
    assert await validate_token(db_session, other) is not None
    assert await validate_token(db_session, second) is not None


@pytest.mark.asyncio
async def test_link_limit_is_five_per_user_and_chat(db_session: AsyncSession) -> None:
    for _ in range(5):
        await create_token(db_session, USER, channel_id=1)

    with pytest.raises(TokenRateLimitError) as caught:
        await create_token(db_session, USER, channel_id=1)
    assert caught.value.retry_at is not None
    assert await create_token(db_session, USER, channel_id=2)


@pytest.mark.asyncio
async def test_rate_limited_joiner_is_told_when_to_retry(bot_db: AsyncSession) -> None:
    for _ in range(5):
        await create_token(bot_db, USER, CHANNEL)
    app = _app()

    await on_join_request(_join_update(), MagicMock(application=app))

    (message,) = _sent(app, USER)
    _assert_deliverable(message)
    assert "too many" in message["text"].lower()
    assert "Send /verify to me in a private chat in about 24 hours" in message["text"]


# 10. Join burst


@pytest.mark.asyncio
async def test_join_burst_sends_one_notice(bot_db: AsyncSession) -> None:
    app = _app()

    for offset in range(15):
        await on_join_request(_join_update(user_id=7000 + offset), MagicMock(application=app))

    await drain_alerts()
    (notice,) = _sent(app, OPS)
    assert "10 join requests in 5 minutes; joiners are still verified one by one" in notice["text"]
    assert _buttons(notice) == []
    _assert_deliverable(notice)


def test_join_burst_is_announced_again_in_a_later_window(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(join_velocity, "time", MagicMock(monotonic=lambda: now[0]))
    tracker = join_velocity.JoinVelocityTracker(burst_threshold=2, window_seconds=60.0)

    first = [tracker.record_join(1).burst_started for _ in range(4)]
    now[0] += 61.0
    later = [tracker.record_join(1).burst_started for _ in range(3)]

    assert first == [False, True, False, False]
    assert later == [False, True, False]
