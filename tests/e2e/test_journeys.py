"""Suite A: the journeys a joiner and an admin go through, on real browser engines.

Nothing is seeded: the community is set up through the bot's own buttons and wizard. A hold is
produced by R6, a second account in the browser of an admitted member.
"""

from __future__ import annotations

import time

import pytest

import actions as a
import harness

pytestmark = pytest.mark.e2e

ALL = list(a.PROFILES)
CHAT_TYPES = ("supergroup", "channel")
# Journeys that run once per profile alternate the chat type.
CHAT_OF = dict(zip(ALL, ("supergroup", "channel", "supergroup", "channel", "supergroup"),
                   strict=True))
SECOND = harness.Persona(first_name="Sam", username="sam_second", typing_seed=11)


def _hold(web, fake, profile, chat_type):
    """Admit one account, then let a second account join from the same browser."""
    community = a.install(fake, chat_type)
    persona = harness.Persona()
    member = a.user_for(fake, persona)
    link = a.ask_to_join(community, member)
    context = web.context(link, profile, persona)
    assert a.verify_in(context, link, profile, persona).shown == "success"
    second = a.user_for(fake, SECOND)
    visit = a.verify_in(context, a.ask_to_join(community, second), profile, SECOND)
    return community, member, second, visit


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("chat_type", CHAT_TYPES)
def test_join_request_to_member(chat_type, name, app, fake, web):
    profile = a.PROFILES[name]
    persona = harness.Persona()
    community = a.install(fake, chat_type)
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    assert link.startswith(f"{app.url}/verify?token="), link
    invite = a.dms(fake, user)[-1]
    assert community.title in invite

    before = fake.member(community.protected, user)
    # Asking to join changes nothing about them until they are approved.
    assert before["status"] == "left"
    assert fake.pending_requests(community.protected) == [user]

    visit = a.verify_in(web.context(link, profile, persona), link, profile, persona)

    body = visit.sent
    assert not {"typed_text", "capture_method", "keystrokes"} & body.keys()
    assert body["device_type"] == ("mobile" if profile.mobile else "desktop")
    assert not body["visitor_id"].startswith("fb_"), "FingerprintJS did not run"
    assert body["env_flags"]["webdriver"] is False
    assert body["env_flags"]["headless_ua"] is False
    assert visit.shown == "success", f"page showed {visit.shown!r}; {a.describe(community, user)}"
    a.assert_outcome(community, user, "ADMIT", "an ordinary joiner")
    audit = [m.text for m in fake.messages(community.log)]
    # A chat becomes the log chat only after one line was posted there.
    assert audit == [
        f"For {community.title} I will post here a record of every decision: one line each "
        "time someone is let in, held, refused, approved, declined, banned or unbanned, an "
        "appeal is opened or answered, a join request is closed after 14 days or a name "
        "changes.",
        f"\u2705 VERIFIED and let in: {persona.first_name} (@{persona.username}), user ID {user}. Passed the check.",
    ]
    # The invite, then the admitted DM, sent while Telegram still lets the bot write.
    assert len(a.dms(fake, user)) == 2, a.dms(fake, user)
    refused = [(c["method"], c["rule_id"]) for c in fake.calls() if not c["ok"]]
    assert refused == []
    if chat_type == "channel":
        assert not [c for c in fake.calls() if c["method"] == "restrictChatMember"]


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("chat_type", CHAT_TYPES)
def test_hold_then_approve(chat_type, name, app, fake, web):
    community, _, second, visit = _hold(web, fake, a.PROFILES[name], chat_type)
    assert visit.shown == "pending", f"page showed {visit.shown!r}"
    a.assert_outcome(community, second, "HOLD", "R6, a second account in one browser")

    details = a.press_and_wait(
        fake, community.admin, f"details_{community.protected}_{second}", f"User ID: {second}",
        chat_id=community.alerts,
    )
    assert "sam_second" in details.text, details.text
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{second}", "Approved",
        chat_id=community.alerts,
    )
    member = fake.member(community.protected, second)
    assert member["status"] == "member", a.describe(community, second)
    assert second not in fake.pending_requests(community.protected)
    assert a.told_approved(a.dms(fake, second)[-1]), (
        f"approved, but not told they are being let in: {a.dms(fake, second)}"
    )


@pytest.mark.parametrize("name", ALL)
def test_hold_then_deny_and_ban(name, start_app, fake, web):
    app = start_app()
    community, member, second, _ = _hold(web, fake, a.PROFILES[name], CHAT_OF[name])
    a.assert_outcome(community, second, "HOLD", "R6, a second account in one browser")
    a.press_and_wait(
        fake, community.admin, f"deny_{community.protected}_{second}", "denied and banned",
        chat_id=community.alerts,
    )
    state = fake.member(community.protected, second)
    assert state["status"] == "kicked", a.describe(community, second)
    assert second not in fake.pending_requests(community.protected)
    declined = [
        c for c in fake.calls()
        if c["method"] == "declineChatJoinRequest" and c["ok"] and c["params"]["user_id"] == second
    ]
    assert declined, "the join request was not declined"
    assert a.dms(fake, second)[-1] == "denied", a.dms(fake, second)
    bans = a.httpx.get(
        f"{app.url}/api/admin/bans", headers={"x-admin-key": harness.ADMIN_KEY}, trust_env=False
    ).json()
    mine = [b for b in bans if b["telegram_user_id"] == second]
    assert len(mine) == 1, f"expected one ban record for {second}, got {bans}"
    assert fake.member(community.protected, member)["status"] == "member"


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("chat_type", CHAT_TYPES)
def test_admit_failed_then_retry(chat_type, name, app, fake, web, row_name):
    profile = a.PROFILES[name]
    persona = harness.Persona()
    community = a.install(fake, chat_type)
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    page = web.context(link, profile, persona).new_page()
    assert a.open_link(page, link) == "form"
    a.fill_form(page, profile, persona)
    without_invite = tuple(r for r in a.rights_for(chat_type) if r != "can_invite_users")
    fake.set_bot(community.protected, by_user_id=community.admin, rights=without_invite)
    page.click("#submit")
    page.wait_for_selector(a.END_STATES, timeout=30_000)

    assert page.evaluate(a.SHOWN) == "pending", a.describe(community, user)
    assert user in fake.pending_requests(community.protected)
    assert fake.member(community.protected, user)["status"] != "member"
    assert a.told_not_let_in(a.dms(fake, user)[-1]), a.dms(fake, user)
    a.settle(fake)
    cards = [m for m in a.alerts_about(community, user) if "COULD NOT ADMIT" in m.text]
    assert len(cards) == 1, a.describe(community, user)
    assert a.INVITE_RIGHT in cards[0].text and "Approve (retry)" in cards[0].text, cards[0].text
    assert f"permit_{community.protected}_{user}" in cards[0].buttons, cards[0].buttons
    assert not [t for t in a.dms(fake, user) if "you're in" in t.lower()], a.dms(fake, user)

    fake.set_bot(community.protected, by_user_id=community.admin, rights=a.rights_for(chat_type))
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{user}", "Approved",
        chat_id=community.alerts,
    )
    assert fake.member(community.protected, user)["status"] == "member", a.describe(community, user)
    assert user not in fake.pending_requests(community.protected)
    assert a.told_approved(a.dms(fake, user)[-1]), (
        f"approved, but not told they are being let in: {a.dms(fake, user)}"
    )


def test_nothing_is_collected_before_consent(app, fake, web):
    community = a.install(fake)
    persona = harness.Persona()
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    page = web.context(link, a.DESKTOP, persona).new_page()
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    assert a.open_link(page, link) == "form"
    page.wait_for_load_state("networkidle")

    early = [u for u in requests if "/api/verify/" in u or u.startswith(harness.FINGERPRINT_URL_PREFIX)]
    assert not early, early
    assert page.evaluate("localStorage.getItem('singulr_device_token')") is None
    page.check("#privacy")
    page.wait_for_load_state("networkidle")
    assert not [u for u in requests if "/api/verify/" in u], requests
    assert page.evaluate("localStorage.getItem('singulr_device_token')") is None

    page.click("#submit")
    page.wait_for_selector(a.END_STATES, timeout=30_000)
    assert page.evaluate(a.SHOWN) == "success"
    checks = [u.rsplit("/", 1)[-1] for u in requests if "/api/verify/" in u]
    assert checks == ["precheck", "precheck", "submit"]
    assert [u for u in requests if u.startswith(harness.FINGERPRINT_URL_PREFIX)]
    assert page.evaluate("localStorage.getItem('singulr_device_token')")
    a.assert_outcome(community, user, "ADMIT", "consent first")


@pytest.mark.parametrize("name", ALL)
def test_expired_link(name, start_app, fake, web, row_name):
    start_app(TOKEN_EXPIRY_MINUTES="1")
    profile = a.PROFILES[name]
    persona = harness.Persona()
    community = a.install(fake, CHAT_OF[name])
    user = a.user_for(fake, persona)
    old = a.ask_to_join(community, user)
    time.sleep(61)

    context = web.context(old, profile, persona)
    page = context.new_page()
    assert a.open_and_verify(page, old) == "expired"
    text = page.inner_text("#expired")
    assert community.title in text and "send /verify" in text, text
    assert not page.is_visible("#channel-link"), "an Open button for a chat they are not in"
    page.close()
    a.observe(row_name, f"expired page: {text!r}. The first join request is still pending, and "
              "a real Telegram client offers no second request while one is pending "
              "(field knowledge, not checked).")

    new = a.ask_to_join(community, user)
    assert new != old
    assert a.verify_in(context, new, profile, persona).shown == "success"
    a.assert_outcome(community, user, "ADMIT", "second try after an expired link")


@pytest.mark.parametrize("name", ALL)
def test_reused_link(name, app, fake, web, row_name):
    profile = a.PROFILES[name]
    persona = harness.Persona()
    community = a.install(fake, CHAT_OF[name])
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    context = web.context(link, profile, persona)
    assert a.verify_in(context, link, profile, persona).shown == "success"
    sent = len(a.dms(fake, user))

    again = a.verify_in(context, link, profile, persona)
    assert again.shown == "expired", f"a used link showed {again.shown!r}: {again.text!r}"
    assert not again.sent, "a used link let the page submit again"
    said = again.text.lower()
    assert "already used" in said and "send /verify" in said, again.text
    reopened = context.new_page()
    assert a.open_and_verify(reopened, link) == "expired"
    assert reopened.is_visible("#channel-link"), "a member lost the button that opens the chat"
    reopened.close()
    assert len(a.dms(fake, user)) == sent, a.dms(fake, user)
    a.assert_outcome(community, user, "ADMIT", "after reusing the link")
    a.observe(row_name, f"an admitted member who reopens the link reads: {again.text!r}")


@pytest.mark.parametrize("name", ["desktop-chromium", "iphone-webkit"])
def test_app_restart_while_a_request_waits(name, app, fake, web):
    profile = a.PROFILES[name]
    persona = harness.Persona()
    community = a.install(fake, CHAT_OF[name])
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    app.restart()
    assert a.verify_in(web.context(link, profile, persona), link, profile, persona).shown == (
        "success"
    ), a.describe(community, user)
    a.assert_outcome(community, user, "ADMIT", "X20, same link after a restart")


@pytest.mark.parametrize("name", ["desktop-chromium", "iphone-webkit"])
def test_join_request_while_the_app_is_down(name, app, fake, web):
    profile = a.PROFILES[name]
    persona = harness.Persona()
    community = a.install(fake, CHAT_OF[name])
    user = a.user_for(fake, persona)
    app.stop()
    assert a.request_join(community, user), "the fake did not queue the request"
    app.start()
    try:
        link = a.wait_new(fake, user, 0, "Finish joining").links[0]
    except AssertionError:
        raise AssertionError(
            "X20: a join request made while the app was down never got a link; the person is "
            f"left waiting with no message. {a.describe(community, user)}"
        ) from None
    assert a.verify_in(web.context(link, profile, persona), link, profile, persona).shown == (
        "success"
    )
    a.assert_outcome(community, user, "ADMIT", "X20, request made while down")
