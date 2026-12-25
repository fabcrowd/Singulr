"""What admins do in Telegram's own interface, and what happens around the bot being down.

Bans and unbans made outside the bot, restarts with queued updates, a second press of a
button, the fallback with no alerts chat, and one community removing the bot.
"""

from __future__ import annotations

import time

import pytest

import actions as a

pytestmark = pytest.mark.e2e


def _rejoin(community, user: int, device) -> a.Answer:
    """The same account leaves the removed list's past behind and verifies again."""
    return a.api_verify(a.ask_to_join(community, user), device)


def _held(community, first_name: str = "Sam") -> int:
    device = a.Device()
    a.join_by_api(community, device)
    second, answer = a.join_by_api(community, device, first_name=first_name)
    a.assert_outcome(community, second, "HOLD", f"setup: R6 ({answer})")
    return second


def _settle(community) -> None:
    """Updates are handled in order: the answer to /help proves the earlier ones are done."""
    fake = community.fake
    before = len(fake.messages(community.admin))
    fake.send(community.admin, "/help")
    a.wait_new(fake, community.admin, before, "Other commands")


def test_ban_made_in_telegram_forever(app, fake):
    """E10 without a browser: the account's own device, new account."""
    community = a.install(fake)
    device = a.Device()
    user, _ = a.join_by_api(community, device)
    a.assert_outcome(community, user, "ADMIT", "setup")
    fake.set_member(community.protected, user, by_user_id=community.admin, status="kicked")
    _settle(community)
    second, answer = a.join_by_api(community, device)
    a.assert_outcome(community, second, "DENY", f"E10, banned in Telegram ({answer})")


def test_temporary_ban_made_in_telegram_is_not_recorded(app, fake):
    community = a.install(fake)
    device = a.Device()
    user, _ = a.join_by_api(community, device)
    fake.set_member(
        community.protected, user, by_user_id=community.admin, status="kicked",
        until_date=int(time.time()) + 3600,
    )
    _settle(community)
    # Telegram lifts it when the time is up; no admin does anything in the bot.
    fake.set_member(community.protected, user, by_user_id=community.admin, status="left")
    _settle(community)
    answer = _rejoin(community, user, device)
    assert answer.decision == "approve", f"after a temporary ban: {answer}"
    assert fake.member(community.protected, user)["status"] == "member"


@pytest.mark.parametrize("banned_with", ["the-bot", "telegram"])
def test_unban_made_in_telegram(banned_with, app, fake):
    community = a.install(fake)
    device = a.Device()
    if banned_with == "the-bot":
        user, device = a.banned_by_api(community)
    else:
        user, _ = a.join_by_api(community, device)
        fake.set_member(community.protected, user, by_user_id=community.admin, status="kicked")
        _settle(community)
    fake.set_member(community.protected, user, by_user_id=community.admin, status="left")
    _settle(community)
    assert fake.member(community.protected, user)["status"] == "left", "unbanned is not a member"
    since = len(fake.messages(community.alerts))
    answer = _rejoin(community, user, device)
    assert fake.member(community.protected, user)["status"] == "member", (
        f"unbanned in Telegram, verified again, still refused: {answer}; "
        f"{[m.text for m in fake.messages(community.alerts)[since:]]}"
    )


def test_join_requests_older_than_five_minutes(app, fake):
    community = a.install(fake)
    old = [a.new_user(fake, "Olga"), a.new_user(fake, "Otto")]
    fresh = a.new_user(fake, "Fred")
    alerts = len(fake.messages(community.alerts))
    app.stop()
    for user in old:
        assert a.request_join(community, user, age_seconds=400)
    assert a.request_join(community, fresh, age_seconds=60)
    app.start()
    a.wait_new(fake, fresh, 0, "Finish joining")
    notice = fake.wait_for(
        "one alert about the old requests",
        lambda: [m for m in fake.messages(community.alerts)[alerts:] if "not running" in m.text],
        timeout=45,
    )
    assert len(notice) == 1, [m.text for m in notice]
    assert all(str(user) in notice[0].text for user in old), notice[0].text
    assert str(fresh) not in notice[0].text, notice[0].text
    assert [a.dms(fake, user) for user in old] == [[], []]
    assert set(old) <= set(fake.pending_requests(community.protected))
    attempted = [
        c for c in fake.calls()
        if c["method"] == "sendMessage" and c["params"].get("chat_id") in old
    ]
    assert not attempted, f"the bot tried to message a person it may not: {attempted}"


@pytest.mark.parametrize("button", ["permit", "deny"])
def test_button_pressed_while_the_app_was_down(button, app, fake):
    community = a.install(fake)
    held = _held(community)
    data = f"{button}_{community.protected}_{held}"
    app.stop()
    a.press(fake, community.admin, data, chat_id=community.alerts)
    app.start()
    wanted = "member" if button == "permit" else "kicked"
    fake.wait_for(
        f"the queued press to take effect; {a.describe(community, held)}",
        lambda: fake.member(community.protected, held)["status"] == wanted,
    )


@pytest.mark.parametrize("button", ["permit", "deny"])
def test_second_press_says_already_done(button, app, fake):
    community = a.install(fake)
    held = _held(community)
    data = f"{button}_{community.protected}_{held}"
    first = "Approved" if button == "permit" else "denied and banned"
    a.press_and_wait(fake, community.admin, data, first, chat_id=community.alerts)
    a.settle(fake)  # Deny also sends "Linked accounts" a moment later
    member = fake.member(community.protected, held)
    before = len(fake.messages(community.alerts))
    fake.press(community.admin, data, chat_id=community.alerts)
    reply = a.wait_new(fake, community.alerts, before).text
    assert "already" in reply.lower(), f"second press answered {reply!r}"
    assert fake.member(community.protected, held) == member


def test_no_alerts_chat_alerts_go_to_the_installer(app, fake):
    community = a.install(fake, alerts_chat=False)
    held = _held(community)
    card = a.alerts_about(community, held)
    assert len(card) == 1, a.describe(community, held)
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{held}", "Approved",
        chat_id=community.admin,
    )
    assert fake.member(community.protected, held)["status"] == "member"


def _lists_held(community) -> str:
    """What /held answers this community's admin in private."""
    fake = community.fake
    a.settle(fake)
    before = len(fake.messages(community.admin))
    fake.send(community.admin, "/held")
    a.wait_new(fake, community.admin, before)
    a.settle(fake)
    return "\n".join(
        " ".join([m.text, *m.buttons]) for m in fake.messages(community.admin)[before:]
    )


def test_held_person_whose_request_is_gone_leaves_held(app, fake):
    community = a.install(fake)
    held = _held(community)
    assert str(held) in _lists_held(community)
    fake.decline_in_telegram(community.protected, held)
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{held}",
        "This person is no longer waiting. They can ask to join again.",
        chat_id=community.alerts,
    )
    after = _lists_held(community)
    assert str(held) not in after, after


@pytest.mark.parametrize("how", ["leaves", "unbanned"])
def test_held_person_gone_in_telegram_leaves_held(how, app, fake):
    community = a.install(fake)
    held = _held(community)
    assert str(held) in _lists_held(community)
    first = "member" if how == "leaves" else "kicked"
    by = held if how == "leaves" else community.admin
    fake.set_member(community.protected, held, by_user_id=community.admin, status=first)
    fake.set_member(community.protected, held, by_user_id=by, status="left")
    after = _lists_held(community)
    assert str(held) not in after, f"/held still lists the person: {after}"


@pytest.mark.parametrize("decision", ["would-admit", "would-hold"])
def test_other_community_removes_the_bot_while_a_check_is_pending(decision, start_app, fake):
    # The first chats the fake makes are A's; A is the primary chat of the deployment,
    # so anything that falls back to the global settings would reach A.
    start_app(
        CHANNEL_ID="-1001000000001", ADMIN_OPS_CHAT_ID="-1001000000002",
        LOG_CHANNEL_ID="-1001000000003",
    )
    first = a.install(fake, title="Harbor Readers")
    assert (first.protected, first.alerts) == (-1001000000001, -1001000000002)
    other = a.install(fake, title="Cedar Club", admin_name="Robin", short="Cedar")
    device = a.Device()
    if decision == "would-hold":
        a.join_by_api(other, device)
    user = a.new_user(fake)
    link = a.ask_to_join(other, user)
    theirs = (first.alerts, first.log, first.admin)
    before = [len(fake.messages(chat)) for chat in theirs]

    def remove() -> None:
        fake.set_bot(other.protected, by_user_id=other.admin, status="kicked")
        _settle(other)

    answer = a.api_verify(link, device, between=remove)
    _settle(first)
    new = [
        [m.text for m in fake.messages(chat)[count:] if "Other commands" not in m.text]
        for chat, count in zip(theirs, before, strict=True)
    ]
    assert new == [[], [], []], f"reached community A (alerts, log, admin DM): {new}"
    assert answer.decision != "approve", answer
    assert "Finish joining" not in a.dms(fake, user)[-1], (
        f"the joiner was told nothing: {answer}; {a.dms(fake, user)}"
    )
