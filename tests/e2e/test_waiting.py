"""People who wait for an admin without a check, stored appeals, and rule R11.

The ten-minute reminder digest and the 14-day close need hours or days of real time, so
they are left to the unit tests.
"""

from __future__ import annotations

import json

import pytest

import actions as a

pytestmark = pytest.mark.e2e


def _held_cards(community) -> list:
    """What /held answers this community's admin in private."""
    fake = community.fake
    a.settle(fake)
    before = len(fake.messages(community.admin))
    fake.send(community.admin, "/held")
    a.wait_new(fake, community.admin, before)
    a.settle(fake)
    return fake.messages(community.admin)[before:]


def _card(community, user: int):
    cards = _held_cards(community)
    listed = [m for m in cards if any(b.endswith(f"_{user}") for b in m.buttons)]
    assert len(listed) == 1, f"/held lists {user} {len(listed)} times: {[m.text for m in cards]}"
    return listed[0]


def _no_link(community) -> int:
    """A joiner the bot cannot send a link to."""
    fake = community.fake
    user = a.new_user(fake, "Quinn")
    fake.block(user)
    assert a.request_join(community, user)
    fake.wait_for("the failed link message", lambda: any(
        c["method"] == "sendMessage" and c["params"].get("chat_id") == user for c in fake.calls()
    ))
    a.settle(fake)
    return user


def test_link_not_sent_then_let_in(app, fake):
    community = a.install(fake)
    user = _no_link(community)
    card = _card(community, user)
    assert "I could not send this person a link." in card.text, card.text
    data = f"letin_{community.protected}_{user}"
    assert data in card.buttons, card.buttons
    a.press_and_wait(fake, community.admin, data, "Approved. They are in")
    assert fake.member(community.protected, user)["status"] == "member"
    assert not [b for m in _held_cards(community) for b in m.buttons if b.endswith(f"_{user}")]


def test_link_not_sent_then_declined_can_ask_again(app, fake):
    community = a.install(fake)
    user = _no_link(community)
    data = f"decline_{community.protected}_{user}"
    assert data in _card(community, user).buttons
    a.press_and_wait(fake, community.admin, data, "Declined. They can ask to join again")
    assert user not in fake.pending_requests(community.protected)
    assert fake.member(community.protected, user)["status"] == "left", "declined, not banned"
    fake.unblock(user)
    a.settle(fake)
    since = len(fake.messages(community.alerts))  # the "link not sent" alert stays there
    link = a.ask_to_join(community, user)
    answer = a.api_verify(link)
    a.assert_outcome(community, user, "ADMIT", f"after being declined ({answer})", since=since)


def test_request_made_while_the_app_was_down_is_listed(app, fake):
    community = a.install(fake)
    user = a.new_user(fake, "Olga")
    app.stop()
    assert a.request_join(community, user, age_seconds=400)
    app.start()
    fake.wait_for("the bot to read the late request", lambda: any(
        "not running" in m.text for m in fake.messages(community.alerts)
    ), timeout=45)
    card = _card(community, user)
    assert "This person asked to join while I was not running." in card.text, card.text
    assert f"letin_{community.protected}_{user}" in card.buttons, card.buttons
    assert f"decline_{community.protected}_{user}" in card.buttons, card.buttons


def _appeal(community, user: int) -> str:
    """Send /appeal and return the Unban callback of the newest card in the alerts chat."""
    fake = community.fake
    before = len(a.dms(fake, user))
    fake.send(user, "/appeal")
    fake.wait_for("an answer to /appeal", lambda: len(a.dms(fake, user)) > before)
    a.settle(fake)
    cards = [b for m in fake.messages(community.alerts) for b in m.buttons
             if b.startswith("apl_ok_")]
    return cards[-1]


def test_one_decision_settles_every_appeal_card(app, fake):
    community = a.install(fake)
    user, _ = a.banned_by_api(community)
    data = _appeal(community, user)
    assert data in _card_of_appeal(community, data).buttons
    a.press(fake, community.admin, data.replace("apl_ok_", "apl_no_"), chat_id=community.admin)
    fake.wait_for("the person to be told", lambda: "the ban stays" in a.dms(fake, user)[-1])
    reply = a.press_and_wait(
        fake, community.admin, data, "already decided", chat_id=community.alerts
    )
    assert fake.member(community.protected, user)["status"] == "kicked", reply.text
    listed = [b for m in _held_cards(community) for b in m.buttons if b.startswith("apl_")]
    assert not listed, f"/held still lists a decided appeal: {listed}"


def _card_of_appeal(community, data: str):
    cards = _held_cards(community)
    listed = [m for m in cards if data in m.buttons]
    assert listed, f"/held does not list the pending appeal: {[m.text for m in cards]}"
    return listed[-1]


def test_appeal_card_older_than_the_ban_is_out_of_date(app, fake):
    community = a.install(fake)
    user, _ = a.banned_by_api(community)
    data = _appeal(community, user)
    # Unbanned and banned again in Telegram's own interface: a new ban.
    for status in ("left", "kicked"):
        fake.set_member(community.protected, user, by_user_id=community.admin, status=status)
        a.settle(fake)
    a.press_and_wait(
        fake, community.admin, data, "This request is out of date.", chat_id=community.alerts
    )
    assert fake.member(community.protected, user)["status"] == "kicked"


@pytest.mark.parametrize("command", ["/start", "/verify"])
def test_start_and_verify_answer_only_in_private(command, app, fake):
    community = a.install(fake)
    a.settle(fake)
    before = len(fake.messages(community.protected))
    fake.send(community.admin, command, chat_id=community.protected)
    mark = len(fake.messages(community.admin))
    fake.send(community.admin, "/help")
    a.wait_new(fake, community.admin, mark, "Other commands")
    a.settle(fake)
    said = [m.text for m in fake.messages(community.protected)[before:] if m.text != command]
    assert not said, f"{command} in the group was answered there: {said}"


def test_r11_social_blocklist_denies(start_app, fake, tmp_path):
    listed = tmp_path / "blocklist.json"
    listed.write_text(json.dumps({"entries": []}), encoding="utf-8")
    start_app(SOCIAL_BLOCKLIST_PATH=str(listed))
    community = a.install(fake)
    user = a.new_user(fake)
    listed.write_text(
        json.dumps({"entries": [{"telegram_user_id": user, "category": "impersonation"}]}),
        encoding="utf-8",
    )
    answer = a.api_verify(a.ask_to_join(community, user))
    a.assert_outcome(community, user, "DENY", f"R11, blocklisted account ({answer})")
