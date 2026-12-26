"""Suite C: the evader ladder E0-E11 of EXPECTATIONS.md.

The villain joins on a real engine and the admin bans it with the bot's own Ban button. The
rungs that a page cannot produce (claimed values, missing data) use the API.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

import actions as a
import harness

pytestmark = pytest.mark.e2e

RETURN = harness.Persona(first_name="Riley", username="riley_new", typing_seed=23)


def _come_back(
    community, context, profile=a.DESKTOP, persona=RETURN, *, block_script=False,
) -> tuple[int, a.Visit]:
    """A new account opens its link in the given browser context."""
    user = a.user_for(community.fake, persona)
    visit = a.verify_in(
        context, a.ask_to_join(community, user), profile, persona, block_script=block_script
    )
    return user, visit


def _why(rung: str, banned: a.Banned, visit: a.Visit) -> str:
    ids = (banned.visit.sent.get("visitor_id"), (visit.sent or (visit.prechecks or [{}])[-1])
           .get("visitor_id"))
    return f"{rung} (page showed {visit.shown!r}; visitor ids at ban and now: {ids})"


def _fresh(web, community, banned=None, profile=a.DESKTOP, *, same_network=False):
    """A browser with empty storage, on the banned person's network or another one."""
    return web.context(
        community.app_url, profile, RETURN,
        address=banned.address if same_network else harness.new_address(),
    )


@pytest.fixture
def community(app, fake):
    community = a.install(fake)
    community.app_url = app.url
    return community


def test_e0_banned_account_asks_again(community, fake, web):
    banned = a.banned_in_browser(community, web)
    # Telegram keeps a banned account out. It can ask again only if the removed list was
    # cleared without the bot hearing of it (an update older than 24 hours is dropped).
    fake.set_member(
        community.protected, banned.user, by_user_id=community.admin, status="left",
        silent=True,
    )
    sent = len(a.dms(fake, banned.user))
    assert a.request_join(community, banned.user)
    fake.wait_for(
        f"E0/R1: the request to be declined; {a.describe(community, banned.user)}",
        lambda: banned.user not in fake.pending_requests(community.protected),
    )
    assert fake.member(community.protected, banned.user)["status"] != "member"
    # No link: the one message says they are banned and how to appeal.
    answers = a.dms(fake, banned.user)[sent:]
    assert len(answers) == 1, answers
    assert "You are banned from this chat" in answers[0] and "/appeal" in answers[0], answers
    assert "/verify?token=" not in str(fake.messages(banned.user)[-1].links), answers


def test_e1_same_browser(community, web):
    banned = a.banned_in_browser(community, web)
    user, visit = _come_back(community, banned.context)
    a.assert_outcome(community, user, "DENY", _why("E1/R2", banned, visit))


def test_e2_storage_cleared_same_network(community, web):
    banned = a.banned_in_browser(community, web)
    user, visit = _come_back(community, _fresh(web, community, banned, same_network=True))
    a.assert_outcome(community, user, "DENY", _why("E2/R3", banned, visit))


@pytest.mark.parametrize("member", ["no-member-shares", "a-member-shares"])
@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_e3_storage_cleared_other_network(preset, member, app, fake, web):
    expected = {
        "no-member-shares": {"open": "ADMIT+NOTE", "balanced": "HOLD", "strict": "HOLD"},
        "a-member-shares": {"open": "ADMIT", "balanced": "ADMIT+NOTE", "strict": "HOLD"},
    }[member][preset]
    community = a.install(fake, preset=preset)
    community.app_url = app.url
    banned = a.banned_in_browser(community, web)
    if member == "a-member-shares":
        # Somebody with the same machine gets in, approved by the admin where held.
        # A typing seed of their own: the same one would be a copied sample (R9d).
        other, _ = _come_back(
            community, _fresh(web, community, banned), persona=replace(RETURN, typing_seed=29)
        )
        if preset != "open":
            a.press_and_wait(
                fake, community.admin, f"permit_{community.protected}_{other}", "Approved",
                chat_id=community.alerts,
            )
        assert fake.member(community.protected, other)["status"] == "member"
    user, visit = _come_back(community, _fresh(web, community, banned))
    a.assert_outcome(community, user, expected, _why(f"E3 {preset} {member}", banned, visit))


@pytest.mark.parametrize("engines", ["chromium-to-firefox", "firefox-to-chromium"])
@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_e4_another_browser_same_network(preset, engines, app, fake, web):
    """E4/R5b. WebKit and the phone profiles report other screen values, so no pair uses them."""
    community = a.install(fake, preset=preset)
    community.app_url = app.url
    first, second = (a.PROFILES[f"desktop-{name}"] for name in engines.split("-to-"))
    banned = a.banned_in_browser(community, web, first)
    context = _fresh(web, community, banned, second, same_network=True)
    user, visit = _come_back(community, context, second)
    # R5b needs one machine to look the same in both engines: check before relying on it.
    sent = [seen.prechecks[0]["device_profile"] for seen in (banned.visit, visit)]
    assert sent[0] == sent[1], f"the engines report different devices: {sent}"
    assert None not in sent[0].values(), sent[0]
    expected = "ADMIT+NOTE" if preset == "open" else "HOLD"
    a.assert_outcome(community, user, expected, _why(f"E4/R5b {preset} {sent[0]}", banned, visit))


@pytest.mark.parametrize("storage", ["kept", "cleared"])
@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_e12_fingerprint_script_blocked(preset, storage, app, fake, web):
    community = a.install(fake, preset=preset)
    community.app_url = app.url
    banned = a.banned_in_browser(community, web)
    context = (
        banned.context if storage == "kept"
        else _fresh(web, community, banned, same_network=True)
    )
    user, visit = _come_back(community, context, block_script=True)
    seen = (visit.sent or visit.prechecks[-1])["visitor_id"]
    assert seen.startswith("fb_"), f"the fingerprint script was not blocked: {seen}"
    if storage == "kept":
        expected = "DENY"
    else:
        expected = "ADMIT+NOTE" if preset == "open" else "HOLD"
    a.assert_outcome(community, user, expected, _why(f"E12 {preset} {storage}", banned, visit))


@pytest.mark.parametrize("network", ["same-64", "other-64"])
@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_ipv6_network_of_a_ban(preset, network, app, fake):
    """R3 compares the /64 network of an IPv6 address; another /64 leaves R4a."""
    community = a.install(fake, preset=preset)
    before = a.Device(address="2001:db8:5:1::10")
    a.banned_by_api(community, before)
    prefix = f"2001:db8:5:{1 if network == 'same-64' else 2}"
    after = a.Device(visitor_id=before.visitor_id, address=f"{prefix}:aaaa:bbbb:cccc:99")
    user, answer = a.join_by_api(community, after)
    if network == "same-64":
        expected = "DENY"
    else:
        expected = "ADMIT+NOTE" if preset == "open" else "HOLD"
    a.assert_outcome(community, user, expected, f"IPv6 {network} at {preset} ({answer})")


@pytest.mark.parametrize("second", ["desktop-firefox", "android-chromium"])
@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_remembered_browser_of_a_banned_account(preset, second, app, fake, web):
    """A ban remembers each browser the account presented: another account there is denied (R2).

    The banned account itself gets no further: the link it still holds stops working.
    """
    community = a.install(fake, preset=preset)
    persona = harness.Persona(first_name=a.NOTED_NAME, username="support_person", typing_seed=101)
    profile = a.PROFILES[second]
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    first = web.context(link, a.DESKTOP, persona)
    opened = a.verify_in(first, link, a.DESKTOP, persona)
    assert opened.shown == "success"
    a.assert_outcome(community, user, "ADMIT+NOTE", "setup: the account that will be banned")
    # They leave, ask again and get in once more from a second browser.
    fake.set_member(community.protected, user, by_user_id=user, status="left")
    link = a.ask_to_join(community, user)
    other_browser = web.context(link, profile, persona)
    seen = a.verify_in(other_browser, link, profile, persona)
    assert seen.shown == "success", f"setup: the page showed {seen.shown!r}: {seen.text!r}"
    assert fake.member(community.protected, user)["status"] == "member"
    token = seen.sent["device_token"]
    assert token != opened.sent["device_token"], "one browser, not two"
    # They leave and ask again, so they hold an unused link when the admin bans them.
    fake.set_member(community.protected, user, by_user_id=user, status="left")
    held_link = a.ask_to_join(community, user)
    a.ban_from_note(community, user)

    stale = a.verify_in(other_browser, held_link, profile, persona)
    assert stale.shown == "expired", f"the page showed {stale.shown!r}: {stale.text!r}"
    assert not stale.sent, "a banned account reached the form"
    assert fake.member(community.protected, user)["status"] == "kicked"

    stored = other_browser.storage_state()
    again = web.context(held_link, profile, RETURN, storage_state=stored)  # a new address
    new, visit = _come_back(community, again, profile)
    assert (visit.sent or visit.prechecks[0])["device_token"] == token, (
        "the second browser lost its storage"
    )
    a.assert_outcome(community, new, "DENY", f"R2, remembered {second} at {preset}")


def test_e5_another_device_and_network(community, web):
    banned = a.banned_in_browser(community, web)
    phone = a.PROFILES["android-chromium"]
    user, visit = _come_back(community, _fresh(web, community, banned, phone), phone)
    a.assert_outcome(community, user, "ADMIT", _why("E5, by design", banned, visit))


def test_e6_low_fingerprint_confidence(community, web):
    banned = a.banned_in_browser(community, web)
    device = a.Device(visitor_id=banned.visit.sent["visitor_id"])
    user, answer = a.join_by_api(community, device, fingerprint_confidence=0.01)
    a.assert_outcome(community, user, "HOLD", f"E6, same as E3 ({answer})")


def test_e7_claims_another_device_type(community, web):
    banned = a.banned_in_browser(community, web)
    device = a.Device(device_token=banned.visit.sent["device_token"])
    user, answer = a.join_by_api(
        community, device, device_type="mobile", capture_method="input_timing"
    )
    a.assert_outcome(community, user, "DENY", f"E7/R2 ({answer})")


def test_e8_empty_telemetry_is_refused(community, fake, web):
    banned = a.banned_in_browser(community, web)
    visitor_id = banned.visit.sent["visitor_id"]
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    device = a.Device(address=banned.address)
    checked = a.precheck(link, device).json()
    assert checked["allowed"], checked
    for label, changes in (("no typing data", {"keystrokes": []}),
                           ("no environment data", {"env_flags": None})):
        payload = a.submit_payload(link, device, checked, visitor_id=visitor_id, **changes)
        if payload["env_flags"] is None:
            del payload["env_flags"]
        response = a.post(community.app_url, "/api/verify/submit", payload, address=device.address)
        assert response.status_code in (400, 422), f"E8 {label}: {response.status_code} "\
            f"{response.text[:300]}"
    assert fake.member(community.protected, user)["status"] != "member"
    assert user in fake.pending_requests(community.protected)


@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_e9_second_account_in_a_members_browser(preset, app, fake):
    community = a.install(fake, preset=preset)
    device = a.Device()
    first, _ = a.join_by_api(community, device)
    a.assert_outcome(community, first, "ADMIT", "setup: the member")
    second, answer = a.join_by_api(community, device)
    expected = "ADMIT+NOTE" if preset == "open" else "HOLD"
    a.assert_outcome(community, second, expected, f"E9/R6 at {preset} ({answer})")


def test_e10_banned_in_telegram_itself(community, fake, web):
    persona = harness.Persona()
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    context = web.context(link, a.DESKTOP, persona)
    first = a.verify_in(context, link, a.DESKTOP, persona)
    assert first.shown == "success"
    fake.set_member(community.protected, user, by_user_id=community.admin, status="kicked")
    again, visit = _come_back(community, context)
    a.assert_outcome(
        community, again, "DENY",
        f"E10: banned with Telegram's own button, then the same browser (page {visit.shown!r}). "
        "A chat_member update is sent only to a bot that lists it in allowed_updates",
    )


def test_e11_scripted_client_is_out_of_reach(community):
    a.banned_by_api(community)
    user, answer = a.join_by_api(community, a.Device())
    a.assert_outcome(community, user, "ADMIT", f"E11, by design ({answer})")


def test_fallback_id_and_ip_of_a_ban_holds(community):
    """A further rule: with the shared fallback id, R3 gives HOLD instead of DENY."""
    device = a.Device(visitor_id="fb_424242")
    a.banned_by_api(community, device)
    again = a.Device(visitor_id="fb_424242", address=device.address)
    user, answer = a.join_by_api(community, again)
    a.assert_outcome(community, user, "HOLD", f"fallback id and IP of a ban ({answer})")


def test_ban_lists_accounts_sharing_the_device(community, fake):
    """A further rule: the other admitted accounts of the device are listed with Ban buttons."""
    device = a.Device()
    member, _ = a.join_by_api(community, device)
    second, answer = a.join_by_api(community, device)
    a.assert_outcome(community, second, "HOLD", f"setup: R6 ({answer})")
    before = len(fake.messages(community.alerts))
    a.press_and_wait(
        fake, community.admin, f"deny_{community.protected}_{second}", "denied and banned",
        chat_id=community.alerts,
    )
    assert fake.member(community.protected, member)["status"] == "member", "R: never automatic"
    a.settle(fake)
    new = fake.messages(community.alerts)[before:]
    listed = [m for m in new if f"ban_{community.protected}_{member}" in m.buttons]
    assert listed, (
        f"account {member} shares the banned account's device token and no message lists it "
        f"with a Ban button. New alert messages: {[m.text for m in new]}"
    )
