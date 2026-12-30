"""Suite C, second half: the legitimate joiners L2-L15. None of them should need an admin."""

from __future__ import annotations

import pytest

import actions as a
import harness

pytestmark = pytest.mark.e2e

PHONES = ["android-chromium", "iphone-webkit"]


def _phone_join(community, device, *, user=None):
    return a.join_by_api(
        community, device, user=user, device_type="mobile", capture_method="input_timing"
    )


def _browser_join(community, web, profile, persona, **context):
    user = a.user_for(community.fake, persona)
    link = a.ask_to_join(community, user)
    visit = a.verify_in(
        web.context(link, profile, persona, **context), link, profile, persona
    )
    return user, visit


def test_l2_two_people_one_home(app, fake):
    community = a.install(fake)
    home = harness.new_address()
    for name in ("Ana", "Ben"):
        user, answer = a.join_by_api(community, a.Device(address=home), first_name=name)
        a.assert_outcome(community, user, "ADMIT", f"L2 {name} ({answer})")


def test_l3_fifteen_phones_behind_one_carrier_ip(app, fake):
    community = a.install(fake)
    carrier = harness.new_address()
    waiting = []
    for number in range(15):
        user = a.new_user(fake, f"Carrier{number}")
        waiting.append((user, a.ask_to_join(community, user)))
    refused = []
    for number, (user, link) in enumerate(waiting, start=1):
        answer = a.api_verify(
            link, a.Device(visitor_id="0" * 31 + "3", address=carrier),
            device_type="mobile", capture_method="input_timing",
        )
        if answer.decision != "approve":
            refused.append((number, answer.status, answer.decision, answer.detail))
    assert not refused, (
        f"L3: {len(refused)} of 15 phones behind one IP were not admitted "
        f"(phone number, HTTP status, decision, detail): {refused}"
    )
    for user, _ in waiting:
        a.assert_outcome(community, user, "ADMIT", "L3")


@pytest.mark.parametrize("name", PHONES)
def test_l4_same_phone_model_as_a_member(name, app, fake, web, row_name):
    community = a.install(fake)
    profile = a.PROFILES[name]
    one = harness.Persona(first_name="Ana", username="ana_phone")
    two = harness.Persona(first_name="Ben", username="ben_phone", typing_seed=31)
    first, seen_one = _browser_join(community, web, profile, one)
    second, seen_two = _browser_join(community, web, profile, two)
    ids = seen_one.sent["visitor_id"], seen_two.sent["visitor_id"]
    a.observe(row_name, f"FingerprintJS ids of two {name} contexts: {ids}, "
              f"equal: {ids[0] == ids[1]}")
    a.assert_outcome(community, first, "ADMIT", "L4 first phone")
    a.assert_outcome(community, second, "ADMIT", f"L4/R7 second phone, ids {ids}")


@pytest.mark.parametrize("name", PHONES)
def test_l5_same_phone_model_as_a_banned_person(name, app, fake, web, row_name):
    community = a.install(fake)
    profile = a.PROFILES[name]
    banned = a.banned_in_browser(community, web, profile)
    one = harness.Persona(first_name="Ana", username="ana_phone")
    two = harness.Persona(first_name="Ben", username="ben_phone", typing_seed=31)
    first, seen = _browser_join(community, web, profile, one)
    ids = banned.visit.sent["visitor_id"], seen.sent.get("visitor_id")
    a.observe(row_name, f"FingerprintJS ids of the banned {name} context and another: {ids}")
    a.assert_outcome(community, first, "HOLD", f"L5/R4a, no member has that phone, ids {ids}")
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{first}", "Approved",
        chat_id=community.alerts,
    )
    second, seen = _browser_join(community, web, profile, two)
    a.assert_outcome(community, second, "ADMIT+NOTE", f"L5/R4b, a member has that phone, {ids}")


def test_banning_one_phone_does_not_ban_its_twin(start_app, fake):
    app = start_app()
    community = a.install(fake)
    model = "0" * 31 + "7"
    twin, _ = _phone_join(community, a.Device(visitor_id=model))
    a.assert_outcome(community, twin, "ADMIT", "setup: the innocent twin")
    villain = a.new_user(fake, a.NOTED_NAME)
    _, answer = _phone_join(community, a.Device(visitor_id=model), user=villain)
    a.assert_outcome(community, villain, "ADMIT+NOTE", f"setup: the villain ({answer})")
    a.ban_from_note(community, villain)
    bans = a.httpx.get(
        f"{app.url}/api/admin/bans", headers={"x-admin-key": harness.ADMIN_KEY}, trust_env=False
    ).json()
    theirs = [b for b in bans if b["telegram_user_id"] == twin]
    assert not theirs, (
        f"banning {villain} also wrote a ban for {twin}, who only has the same phone model: "
        f"{theirs}"
    )


def test_l6_no_username_no_photo(app, fake):
    community = a.install(fake)
    user = a.new_user(fake, "Lee", username=None, has_photo=False)
    _, answer = a.join_by_api(community, user=user)
    a.assert_outcome(community, user, "ADMIT", f"L6 ({answer})")


@pytest.mark.parametrize("wpm", [20, 140], ids=["slowest", "fastest"])
def test_l7_slow_and_fast_typists(wpm, app, fake, web):
    """Generated timings at the two extremes, not recorded ones."""
    community = a.install(fake)
    persona = harness.Persona(wpm=wpm)
    user, visit = _browser_join(community, web, a.DESKTOP, persona)
    a.assert_outcome(community, user, "ADMIT", f"L7 at {wpm} words per minute ({visit.shown})")


@pytest.mark.parametrize("name", ["desktop-chromium", "android-chromium"])
def test_l8_ad_blocker(name, app, fake, web):
    community = a.install(fake)
    persona = harness.Persona(blocks_fingerprint_script=True)
    user, visit = _browser_join(community, web, a.PROFILES[name], persona)
    assert visit.sent["visitor_id"].startswith("fb_"), visit.sent["visitor_id"]
    a.assert_outcome(community, user, "ADMIT", f"L8 ({visit.shown})")


@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_reload_with_the_script_blocked(preset, app, fake, web):
    """A further rule: the first load had the script, the reload has it blocked."""
    community = a.install(fake, preset=preset)
    persona = harness.Persona()
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    page = web.context(link, a.DESKTOP, persona).new_page()
    sent = []
    page.on(
        "request",
        lambda r: sent.append(r.post_data_json) if "/api/verify/" in r.url else None,
    )
    # The first load runs its checks and then fails to submit, so the link stays unused.
    page.route("**/api/verify/submit", lambda route: route.abort())
    assert a.open_link(page, link) == "form"
    a.fill_form(page, a.DESKTOP, persona)
    page.click("#submit")
    page.wait_for_selector("#match-hint.match-bad", timeout=30_000)
    page.unroute("**/api/verify/submit")
    first = sent[-2]["visitor_id"]  # the last precheck, before the submit
    assert not first.startswith("fb_"), f"the first load had no fingerprint script: {first}"
    a.block_fingerprint_script(page)
    del sent[:]
    assert a.open_link(page, link) == "form"
    a.fill_form(page, a.DESKTOP, persona)
    page.click("#submit")
    page.wait_for_selector(a.END_STATES, timeout=30_000)
    after = sent[-1]["visitor_id"]
    assert after.startswith("fb_"), f"the reload still had the fingerprint script: {after}"
    a.assert_outcome(community, user, "ADMIT", f"reload without the script at {preset}")


@pytest.mark.parametrize("name", PHONES)
def test_l9_word_per_event_keyboard(name, app, fake, web):
    community = a.install(fake)
    profile = a.PROFILES[name]
    persona = harness.Persona()
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    visit = a.verify_in(
        web.context(link, profile, persona), link, profile, persona, by_word=True
    )
    events = len(visit.sent.get("keystrokes", []))
    assert events == 0, f"the page recorded {events} events"
    a.assert_outcome(community, user, "ADMIT", f"L9, {events} input events ({visit.shown})")


def test_l10_fourth_and_sixth_link_in_a_day(app, fake):
    community = a.install(fake)
    user = a.new_user(fake)
    for _ in range(4):
        link = a.ask_to_join(community, user)
    assert link, "the fourth request of the day got no link"
    replies = []
    for _ in range(2):
        before = len(fake.messages(user))
        fake.request_to_join(community.protected, user)
        replies.append(a.wait_new(fake, user, before).text)
    over = replies[-1]
    assert "too many" in over and ("hour" in over or "minute" in over), over
    a.settle(fake)
    assert not a.alerts_about(community, user), a.describe(community, user)


def test_l11_two_chats_one_day(app, fake, web):
    first = a.install(fake, title="Harbor Readers")
    other = a.install(fake, title="Cedar Club", admin_name="Robin", short="Cedar")
    persona = harness.Persona()
    user = a.user_for(fake, persona)
    link_one = a.ask_to_join(first, user)
    link_two = a.ask_to_join(other, user)
    context = web.context(link_one, a.DESKTOP, persona)
    for community, link in ((first, link_one), (other, link_two)):
        visit = a.verify_in(context, link, a.DESKTOP, persona)
        assert visit.shown == "success", f"{community.title}: {visit.shown} {visit.text!r}"
    a.settle(fake)
    for community in (first, other):
        assert fake.member(community.protected, user)["status"] == "member", community.title
        assert not a.alerts_about(community, user), a.describe(community, user)


def test_l12_names_containing_role_words(app, fake):
    community = a.install(fake)
    noted = {}
    for name in ("Modi", "Raymond", "Adminov"):
        user = a.new_user(fake, name, username=f"{name.lower()}_k")
        _, answer = a.join_by_api(community, user=user)
        if a.outcome_problems(community, user, "ADMIT"):
            noted[name] = (answer.decision, a.describe(community, user))
    assert not noted, noted


def test_l13_same_ip_as_a_banned_person(app, fake):
    community = a.install(fake)
    _, device = a.banned_by_api(community)
    user, answer = a.join_by_api(community, a.Device(address=device.address))
    a.assert_outcome(community, user, "ADMIT+NOTE", f"L13/R5, ban under 7 days ({answer})")


@pytest.mark.parametrize("name", ["desktop-safari", "desktop-firefox"])
def test_l14_one_language_desktop(name, app, fake, web):
    community = a.install(fake)
    persona = harness.Persona(one_language=True)
    user, visit = _browser_join(community, web, a.PROFILES[name], persona)
    flags = visit.sent["env_flags"]
    assert flags["languages_count"] == 1, flags
    a.assert_outcome(community, user, "ADMIT", f"L14 with {flags} ({visit.shown})")


def test_l15_burst_of_sixty(app, fake):
    community = a.install(fake)
    waiting = []
    for number in range(60):
        user = a.new_user(fake, f"Burst{number}")
        waiting.append((user, a.ask_to_join(community, user)))
    for user, link in waiting:
        answer = a.api_verify(link, a.Device())
        a.assert_outcome(community, user, "ADMIT", f"L15 ({answer})")
    a.settle(fake)
    notices = [m.text for m in fake.messages(community.alerts) if "JOIN BURST" in m.text]
    assert len(notices) == 1, notices
