"""Round 12: a removal by another bot is not a ban (`tests/e2e/EXPECTATIONS.md`)."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select
from telegram.constants import ChatID

from singulr import db
from singulr.bot.handlers import TELEGRAM_BAN_REASON
from singulr.models import ActionLog, Ban, Profile
from tests import test_action_log_flows as flows

world = flows.world

OTHER_BOT = 777000111
ANONYMOUS = int(ChatID.ANONYMOUS_ADMIN)
PERSON = flows.CLEAN

_PERMISSIONS = (
    "can_send_messages can_send_audios can_send_documents can_send_photos can_send_videos "
    "can_send_video_notes can_send_voice_notes can_send_polls can_send_other_messages "
    "can_add_web_page_previews can_change_info can_invite_users can_pin_messages "
    "can_manage_topics can_edit_tag can_react_to_messages"
).split()


def _bot(user_id: int) -> dict:
    return {"id": user_id, "is_bot": True, "first_name": "Guard", "username": "guard_bot"}


async def _joined(world) -> None:
    """A protected chat with an alerts chat, and one clean member of it."""
    await world.install()
    await world.clean_join()


async def _change(world, old: str, new: str, *, actor: dict) -> None:
    """A `chat_member` update about PERSON made by `actor`."""
    before, after = flows._member(PERSON, old), flows._member(PERSON, new)
    if old == "restricted":
        before.update(dict.fromkeys(_PERMISSIONS, False), is_member=True, until_date=0)
    world.status[world.chat, PERSON] = new
    await world._deliver(
        {
            "chat_member": {
                "chat": flows._chat(world.chat),
                "from": actor,
                "date": int(time.time()),
                "old_chat_member": before,
                "new_chat_member": after,
            }
        }
    )


async def _bans() -> list[Ban]:
    async with db.SessionLocal() as session:
        return list(await session.scalars(select(Ban).where(Ban.telegram_user_id == PERSON)))


async def _profile_statuses() -> set[str]:
    async with db.SessionLocal() as session:
        return set(
            await session.scalars(
                select(Profile.status).where(Profile.telegram_user_id == PERSON)
            )
        )


async def _rows(world, action: str) -> list[ActionLog]:
    return [row for row in await world.log() if row.action == action]


def _asked_about(world, user_id: int) -> list[dict]:
    return [d for n, d in world.calls if n == "getChatMember" and d["user_id"] == user_id]


@pytest.mark.parametrize("old", ["member", "restricted"])
async def test_a_removal_by_another_bot_is_not_a_ban(world, old):
    await _joined(world)
    world.status[world.chat, OTHER_BOT] = "administrator"
    alerts = world.texts(flows.STAFF)

    await _change(world, old, "left", actor=_bot(OTHER_BOT))

    assert await _bans() == []
    assert await _rows(world, "banned") == []
    assert world.texts(flows.STAFF) == alerts
    assert await _profile_statuses() == {"left"}
    assert _asked_about(world, OTHER_BOT) == []

    before = len(world.calls)
    await world.ask_to_join(PERSON)

    assert world.made("declineChatJoinRequest") == []
    assert await _rows(world, "denied") == []
    # It went the normal way: something was done for the person.
    assert any(
        d.get("chat_id") == PERSON or (n == "approveChatJoinRequest" and d["user_id"] == PERSON)
        for n, d in world.calls[before:]
    )


async def test_a_removal_by_a_human_admin_is_still_a_ban(world):
    await _joined(world)

    await _change(world, "member", "left", actor=flows._user(flows.ADMIN))

    assert [(b.channel_id, b.reason, b.status) for b in await _bans()] == [
        (world.chat, TELEGRAM_BAN_REASON, "active")
    ]
    assert [(r.actor_kind, r.actor_id) for r in await _rows(world, "banned")] == [
        ("admin", flows.ADMIN)
    ]


@pytest.mark.parametrize(("reported", "bans"), [("administrator", 1), ("left", 0)])
async def test_the_anonymous_admin_stand_in_is_still_checked(world, reported, bans):
    await _joined(world)
    world.status[world.chat, ANONYMOUS] = reported

    await _change(world, "member", "left", actor=_bot(ANONYMOUS))

    assert len(_asked_about(world, ANONYMOUS)) == 1
    assert len(await _bans()) == bans
    assert len(await _rows(world, "banned")) == bans


async def test_a_lasting_ban_by_another_bot_is_still_learned(world):
    await _joined(world)
    world.status[world.chat, OTHER_BOT] = "administrator"

    await _change(world, "member", "kicked", actor=_bot(OTHER_BOT))

    assert [(b.channel_id, b.status) for b in await _bans()] == [(world.chat, "active")]
    assert len(await _rows(world, "banned")) == 1


async def test_leaving_on_their_own_is_not_a_ban(world):
    await _joined(world)

    await _change(world, "member", "left", actor=flows._user(PERSON))

    assert await _bans() == []
    assert await _rows(world, "banned") == []
    assert await _profile_statuses() == {"left"}
