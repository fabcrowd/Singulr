"""The /appeal way back for someone who was denied or banned by mistake."""

from __future__ import annotations

import pytest

import actions as a

pytestmark = pytest.mark.e2e


def _appeal(community, user: int) -> str:
    """The person sends /appeal in private; return what the bot answers them."""
    fake = community.fake
    a.settle(fake)
    before = len(a.dms(fake, user))
    fake.send(user, "/appeal")
    fake.wait_for("an answer to /appeal", lambda: len(a.dms(fake, user)) > before)
    a.settle(fake)
    return "\n".join(a.dms(fake, user)[before:])


def _cards(community) -> list:
    # A decided card is edited and loses its buttons, but keeps its heading.
    return [m for m in community.fake.messages(community.alerts) if "APPEAL" in m.text]


def _buttons(community) -> dict[str, str]:
    """The newest appeal card's two callback values, by kind."""
    card = _cards(community)[-1]
    return {kind: next(b for b in card.buttons if b.startswith(f"apl_{kind}_"))
            for kind in ("ok", "no")}


def _decide(community, kind: str, user: int) -> None:
    fake = community.fake
    before = len(a.dms(fake, user))
    a.press(fake, community.admin, _buttons(community)[kind], chat_id=community.alerts)
    fake.wait_for("the person to be told", lambda: len(a.dms(fake, user)) > before)


@pytest.mark.parametrize("denied_by", ["admin-ban", "automatic"])
def test_innocent_person_appeals_and_can_join_again(denied_by, app, fake):
    community = a.install(fake)
    if denied_by == "admin-ban":
        user, device = a.banned_by_api(community)
    else:
        _, device = a.banned_by_api(community)
        user, answer = a.join_by_api(community, device)
        a.assert_outcome(community, user, "DENY", f"setup ({answer})")
    assert fake.member(community.protected, user)["status"] == "kicked"

    said = _appeal(community, user)
    assert community.title in said, said
    assert len(_cards(community)) == 1, [m.text for m in _cards(community)]
    assert "APPEAL" in _cards(community)[0].text and str(user) in _cards(community)[0].text

    _decide(community, "ok", user)
    assert "lifted your ban" in a.dms(fake, user)[-1], a.dms(fake, user)[-1]
    assert fake.member(community.protected, user)["status"] == "left", "unbanned, not added"
    # The device that was refused. The admins get a note either way: after the automatic denial
    # the other account's ban still matches it, and the admin-banned account has a role name.
    mark = len(fake.messages(community.alerts))
    again, answer = a.join_by_api(community, device, user=user)
    a.assert_outcome(community, again, "ADMIT+NOTE", f"after the unban ({answer})", since=mark)
    if denied_by == "automatic":
        note = fake.messages(community.alerts)[-1].text
        assert "approved appeal" in note, note


@pytest.mark.parametrize("first", ["undecided", "ban-kept"])
def test_second_appeal_inside_the_week_is_refused_politely(first, app, fake):
    community = a.install(fake)
    user, _ = a.banned_by_api(community)
    _appeal(community, user)
    if first == "ban-kept":
        _decide(community, "no", user)
        assert "the ban stays" in a.dms(fake, user)[-1], a.dms(fake, user)[-1]
        assert fake.member(community.protected, user)["status"] == "kicked"
    said = _appeal(community, user)
    assert "ask again after" in said, f"second /appeal answered {said!r}"
    assert ("the ban stays" in said) == (first == "ban-kept"), said
    assert ("already have your request" in said) == (first == "undecided"), said
    assert len(_cards(community)) == 1, [m.text for m in _cards(community)]


def test_another_communitys_admin_cannot_decide_an_appeal(app, fake):
    community = a.install(fake)
    other = a.install(fake, title="Cedar Club", admin_name="Robin", short="Cedar")
    user, _ = a.banned_by_api(community)
    _appeal(community, user)
    buttons = _buttons(community)
    # A forged press rides on a message with buttons; give their admin one in private.
    mark = len(fake.messages(other.admin))
    fake.send(other.admin, "/setup")
    a.wait_new(fake, other.admin, mark, "Current setup")
    # They can see the card: a plain member of this community's alerts chat.
    fake.set_member(community.alerts, other.admin, by_user_id=community.admin, status="member")
    for data in buttons.values():
        # In the card's own chat a stranger gets silence; from their private chat, a refusal.
        fake.press(other.admin, data, chat_id=community.alerts, forged=True)
        before = len(fake.messages(other.admin))
        fake.press(other.admin, data, chat_id=other.admin, forged=True)
        a.wait_new(fake, other.admin, before, "Only")
    a.settle(fake)
    assert fake.member(community.protected, user)["status"] == "kicked"
    assert not [t for t in a.dms(fake, user) if "lifted your ban" in t or "the ban stays" in t]
    assert not _cards(other), "the other community was sent the appeal"
    _decide(community, "ok", user)  # still open for this chat's own admin
    assert fake.member(community.protected, user)["status"] == "left"


def test_held_person_let_in_through_telegram_leaves_held(app, fake):
    community = a.install(fake)
    device = a.Device()
    a.join_by_api(community, device)
    held, answer = a.join_by_api(community, device, first_name="Sam")
    a.assert_outcome(community, held, "HOLD", f"setup: R6 ({answer})")
    fake.set_member(community.protected, held, by_user_id=community.admin, status="member")
    a.settle(fake)
    before = len(fake.messages(community.admin))
    fake.send(community.admin, "/held")
    a.wait_new(fake, community.admin, before, "Nobody is held")


def test_non_admin_mention_in_the_group_gets_no_reply(app, fake):
    community = a.install(fake)
    member, _ = a.join_by_api(community, a.Device())
    a.settle(fake)
    before = len(fake.messages(community.protected))
    fake.send(member, "@singulr_e2e_bot help me", chat_id=community.protected)
    # Updates are handled in order: the answer to /help proves the mention was handled.
    mark = len(fake.messages(community.admin))
    fake.send(community.admin, "/help")
    a.wait_new(fake, community.admin, mark, "Other commands")
    a.settle(fake)
    replies = [m.text for m in fake.messages(community.protected)[before:]
               if "help me" not in m.text]
    assert not replies, replies
