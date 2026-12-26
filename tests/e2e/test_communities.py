"""Suite E: two communities with different admins (X13, X15, X16, R10)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

import actions as a
import harness

pytestmark = pytest.mark.e2e


@dataclass
class Two:
    a: a.Community
    b: a.Community


def _two(fake, *, preset_b: str = "balanced") -> Two:
    return Two(
        a.install(fake, title="Harbor Readers"),
        a.install(fake, title="Cedar Club", admin_name="Robin", short="Cedar", preset=preset_b),
    )


def _held(community) -> int:
    device = a.Device()
    a.join_by_api(community, device)
    second, answer = a.join_by_api(community, device, first_name="Sam")
    a.assert_outcome(community, second, "HOLD", f"setup: R6 ({answer})")
    return second


def _forge(community, data: str, *, chat_id: int) -> list[str]:
    """A's admin sends callback data of the attacker's choosing; return what the bot says."""
    fake = community.fake
    before = len(fake.messages(chat_id))
    calls = len(fake.calls())
    fake.press(community.admin, data, chat_id=chat_id, forged=True)
    fake.wait_for("the bot to answer the press", lambda: any(
        c["method"] == "answerCallbackQuery" for c in fake.calls()[calls:]))
    # Handlers run one at a time: a later command is answered only after this press.
    mark = len(fake.messages(community.admin))
    fake.send(community.admin, "/help")
    a.wait_new(fake, community.admin, mark, "Other commands")
    return [m.text for m in fake.messages(chat_id)[before:] if "Other commands" not in m.text]


def _dashboard(community) -> None:
    """Make sure A's admin has a message with buttons in the private chat."""
    fake = community.fake
    before = len(fake.messages(community.admin))
    fake.send(community.admin, "/setup")
    a.wait_new(fake, community.admin, before, "Current setup")


def test_a_change_button_of_the_dashboard_opens_its_question(app, fake):
    community = a.install(fake, title="Harbor Readers")
    _dashboard(community)
    before = len(fake.messages(community.admin))
    a.press(fake, community.admin, f"setup_ed_1_{community.protected}")
    a.wait_new(fake, community.admin, before, "Change: Level")


def test_x13_forged_callbacks_for_the_other_community(app, fake):
    two = _two(fake)
    theirs = _held(two.b)
    _held(two.a)
    _dashboard(two.a)
    b_messages = (len(fake.messages(two.b.alerts)), len(fake.messages(two.b.log)))
    ids = f"{two.b.protected}_{theirs}"
    said = {}
    for data in (f"permit_{ids}", f"approve_{ids}", f"deny_{ids}", f"ban_{ids}", f"details_{ids}"):
        said[data] = _forge(two.a, data, chat_id=two.a.alerts)
    for data in (f"setup_pv_{two.b.protected}", f"setup_ed_1_{two.b.protected}",
                 f"setup_rm_ok_{two.b.protected}", f"sec_chan_{two.b.protected}",
                 f"setup_link_{two.b.protected}", f"ban_cat_spam_{ids}",
                 f"ban_sev_high_0_{ids}"):
        said[data] = _forge(two.a, data, chat_id=two.a.admin)
    refusals = ("Only", "expired")
    # A change button is refused in words: silence is what a button nobody handles gives.
    assert said[f"setup_ed_1_{two.b.protected}"], "X13: the change button was not answered"
    answered = {d: t for d, t in said.items() if any(
        not any(word in line for word in refusals) for line in t)}
    assert not answered, f"X13: A's admin got something for B: {answered}"
    a.assert_outcome(two.b, theirs, "HOLD", "X13: B's joiner is untouched")
    a.settle(fake)
    assert b_messages == (len(fake.messages(two.b.alerts)), len(fake.messages(two.b.log)))
    assert _held(two.b), "B's install stopped working"


def test_x15_attach_the_other_communitys_chat(app, fake):
    two = _two(fake)
    _dashboard(two.a)
    said = {}
    for data in (
        f"chatsetup_ops_{two.b.alerts}", f"chatsetup_log_{two.b.log}",
        f"chatattach_ops_{two.b.alerts}_{two.b.protected}",
        f"chatattach_ops_{two.b.alerts}_{two.a.protected}",
        f"chatattach_log_{two.b.log}_{two.a.protected}",
    ):
        said[data] = _forge(two.a, data, chat_id=two.a.admin)
    attached = ("now go to", "now keeps the record", "is now protected")
    taken = {d: t for d, t in said.items() if any(w in x for x in t for w in attached)}
    user = a.new_user(fake)
    a.settle(fake)
    before = len(fake.messages(two.b.log))
    _, answer = a.join_by_api(two.b, user=user)
    a.settle(fake)
    assert not taken, (
        f"X15: A's admin, who is no admin of B's chats, attached them to A: {taken}. B's next "
        f"admission wrote {len(fake.messages(two.b.log)) - before} message(s) to B's log."
    )
    assert len(fake.messages(two.b.log)) == before + 1, answer
    _held(two.b)


@pytest.mark.parametrize("button", ["permit", "approve", "deny", "ban", "details", "ban-steps"])
def test_forged_user_id_of_another_communitys_person(button, app, fake):
    """A's own chat id with the id of somebody who only ever dealt with B."""
    two = _two(fake)
    theirs = _held(two.b)
    _held(two.a)  # puts a card with buttons in A's alerts chat to press from
    ids = f"{two.a.protected}_{theirs}"
    forged = (
        [f"ban_cat_spam_{ids}", f"ban_sev_high_0_{ids}"] if button == "ban-steps"
        else [f"{button}_{ids}"]
    )
    for data in forged:
        said = _forge(two.a, data, chat_id=two.a.alerts)
        assert said == ["I have no record of that person in this chat."], f"{data}: {said}"
    assert fake.member(two.a.protected, theirs)["status"] == "left"
    a.assert_outcome(two.b, theirs, "HOLD", "B's joiner is untouched")
    _, answer = a.join_by_api(two.a, a.Device(), user=theirs)
    a.assert_outcome(two.a, theirs, "ADMIT", f"no ban was written in A ({answer})")


def test_ban_in_one_community_changes_nothing_in_the_other(app, fake):
    two = _two(fake)
    held = _held(two.b)
    member, _ = a.join_by_api(two.b, a.Device(), first_name="Kim")
    for user in (held, member):
        fake.set_member(two.a.protected, user, by_user_id=two.a.admin, status="kicked")
    a.settle(fake)
    assert fake.member(two.b.protected, member)["status"] == "member"
    assert held in fake.pending_requests(two.b.protected)
    before = len(fake.messages(two.b.admin))
    fake.send(two.b.admin, "/held")
    a.wait_new(fake, two.b.admin, before)
    a.settle(fake)
    listed = [b for m in fake.messages(two.b.admin)[before:] for b in m.buttons]
    assert f"permit_{two.b.protected}_{held}" in listed, f"B no longer lists its held joiner: {listed}"


def test_alerts_stay_in_their_community(app, fake):
    two = _two(fake)
    b_chats = (two.b.alerts, two.b.log, two.b.admin)
    before = [len(fake.messages(c)) for c in b_chats]
    held = _held(two.a)
    a.press_and_wait(
        fake, two.a.admin, f"deny_{two.a.protected}_{held}", "denied and banned",
        chat_id=two.a.alerts,
    )
    a.banned_by_api(two.a)
    a.settle(fake)
    assert before == [len(fake.messages(c)) for c in b_chats], (
        [m.text for m in fake.messages(two.b.alerts)]
    )


@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_x16_ban_in_a_never_denies_in_b(preset, app, fake, row_name):
    two = _two(fake, preset_b=preset)
    expected = "ADMIT+NOTE" if preset == "open" else "HOLD"
    user, device = a.banned_by_api(two.a)
    results = {}

    # The same account, the same device with a new account, the same device model.
    a.join_by_api(two.b, device, user=user)
    results["same account and device"] = a.outcome_problems(two.b, user, expected)
    cards = [m.text for m in a.alerts_about(two.b, user)]
    a.observe(row_name, f"B's admins read, for a person banned in A: {cards}")

    _, villain2 = a.banned_by_api(two.a)
    second, _ = a.join_by_api(two.b, a.Device(device_token=villain2.device_token))
    results["new account, banned device token"] = a.outcome_problems(two.b, second, expected)

    _, villain3 = a.banned_by_api(two.a)
    third, _ = a.join_by_api(two.b, a.Device(visitor_id=villain3.visitor_id))
    results["new account, banned fingerprint"] = a.outcome_problems(two.b, third, expected)

    _, villain4 = a.banned_by_api(two.a)
    fourth, _ = a.join_by_api(two.b, a.Device(address=villain4.address))
    results["new account, only the banned IP"] = a.outcome_problems(two.b, fourth, "ADMIT")

    wrong = {k: v for k, v in results.items() if v}
    assert not wrong, f"R10 at {preset}: {wrong}"


def test_each_community_gets_its_own_ban_record(app, fake):
    two = _two(fake)
    user, device = a.banned_by_api(two.a)
    _, answer = a.join_by_api(two.b, device, user=user)
    a.assert_outcome(two.b, user, "HOLD", f"setup: R10 ({answer})")
    a.press_and_wait(
        fake, two.b.admin, f"deny_{two.b.protected}_{user}", "denied and banned",
        chat_id=two.b.alerts,
    )
    again = a.Device(device_token=device.device_token, address=harness.new_address())
    second, answer = a.join_by_api(two.b, again)
    a.assert_outcome(
        two.b, second, "DENY",
        "B banned this account and device itself, so R2 applies in B with a new account "
        f"({answer})",
    )
