"""Suite D: the attack rows X1-X20 of EXPECTATIONS.md (X13, X15, X16 are in test_communities).

Direct HTTP where the attack needs no browser.
"""

from __future__ import annotations

import random

import pytest

import actions as a
import harness

pytestmark = pytest.mark.e2e


def _status(app, address):
    """One precheck with a token nobody else used, so only the per-address limit counts."""
    payload = {"token": a.uuid.uuid4().hex, "visitor_id": "v"}
    return a.post(app.url, "/api/verify/precheck", payload, address=address).status_code


def _held(community) -> int:
    """A joiner held by R6: the second account of one device."""
    device = a.Device()
    first, answer = a.join_by_api(community, device)
    assert answer.decision == "approve", answer
    second, answer = a.join_by_api(community, device, first_name="Sam")
    a.assert_outcome(community, second, "HOLD", f"setup: R6 ({answer})")
    return second


@pytest.mark.parametrize("how", ["automatic-deny", "admin-deny-and-ban"])
def test_deny_tells_how_to_appeal(how, app, fake, web):
    """The DENY row of the Outcomes table: not admitted, and how to appeal."""
    community = a.install(fake)
    page_text = ""
    if how == "automatic-deny":
        banned = a.banned_in_browser(community, web)
        persona = harness.Persona(first_name="Riley", username="riley_new")
        user = a.user_for(fake, persona)
        visit = a.verify_in(
            banned.context, a.ask_to_join(community, user), a.DESKTOP, persona
        )
        page_text = visit.text
    else:
        user = _held(community)
        a.press_and_wait(
            fake, community.admin, f"deny_{community.protected}_{user}", "denied and banned",
            chat_id=community.alerts,
        )
    if how == "automatic-deny":
        a.assert_outcome(community, user, "DENY", how)
    else:  # the admin's own press adds replies to the alerts chat
        assert fake.member(community.protected, user)["status"] == "kicked"
    told = a.dms(fake, user)[-1]
    shown = [told, page_text] if how == "automatic-deny" else [told]
    assert all("/appeal" in text for text in shown), (
        f"DENY does not say how to appeal. Telegram DM: {told!r}; page: {page_text!r}"
    )


def test_x1_used_link_says_it_was_used(app, fake, web):
    community = a.install(fake)
    persona = harness.Persona()
    user = a.user_for(fake, persona)
    link = a.ask_to_join(community, user)
    context = web.context(link, a.DESKTOP, persona)
    assert a.verify_in(context, link, a.DESKTOP, persona).shown == "success"
    text = a.verify_in(context, link, a.DESKTOP, persona).text
    assert "already used" in text.lower() and "send /verify" in text.lower(), (
        f"X1: the page does not say the link was used and what to do: {text!r}"
    )


def test_x2_submit_without_precheck(app, fake):
    community = a.install(fake)
    other = a.ask_to_join(community, a.new_user(fake))
    sentence = a.precheck(other, a.Device()).json()["sentence"]
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    device = a.Device()
    payload = a.submit_payload(link, device, {"sentence": sentence, "challenge_secret": "x"})
    response = a.post(app.url, "/api/verify/submit", payload, address=device.address)
    assert response.status_code == 400, f"{response.status_code} {response.text}"
    assert user in fake.pending_requests(community.protected)


def test_x3_forged_challenge_proof(app, fake):
    community = a.install(fake)
    user = a.new_user(fake)
    answer = a.api_verify(a.ask_to_join(community, user), challenge_proof="0" * 64)
    assert (answer.status, answer.detail) == (400, "challenge_invalid"), answer
    assert user in fake.pending_requests(community.protected)


def test_x4_forged_forwarded_for_from_untrusted_peer(start_app):
    # Uvicorn itself believes a loopback peer's header unless told otherwise, so the test's
    # own address has to be made as untrusted as a remote one.
    app = start_app(TRUSTED_PROXY_IPS="", FORWARDED_ALLOW_IPS="192.0.2.1")
    codes = [_status(app, harness.new_address()) for _ in range(40)]
    assert 429 in codes, (
        f"X4: 40 requests with 40 forged addresses were never limited, so the header of an "
        f"untrusted peer was believed: {codes}"
    )


def test_x5_flood_past_the_rate_limit(app, fake, web):
    community = a.install(fake)
    link = a.ask_to_join(community, a.new_user(fake))
    flooder, other = harness.new_address(), harness.new_address()
    codes = [_status(app, flooder) for _ in range(40)]
    assert codes[-1] == 429, codes
    assert a.precheck(link, a.Device(address=other)).status_code == 200, "another IP is affected"
    # A valid link is limited by itself, not by its address: use this one up.
    device = a.Device(address=flooder)
    link = a.ask_to_join(community, a.new_user(fake))
    spent = [a.precheck(link, device).status_code for _ in range(12)]
    assert spent[0] == 200 and spent[-1] == 429, spent
    second = a.ask_to_join(community, a.new_user(fake))
    assert a.precheck(second, device).status_code == 200, "another link is affected"
    context = web.context(link, a.DESKTOP, address=flooder)
    page = context.new_page()
    shown = a.open_link(page, link)
    text = page.inner_text(f"#{shown}")
    assert "Too many attempts" in text and "restricted" not in text.lower(), text


def test_x6_oversize_requests(app, fake):
    community = a.install(fake)
    big = "x" * 1_000_000
    cases = {
        "1 MB of typed text": {"typed_text": big},
        "10,000 key events": {"keystrokes": a.key_events("x" * 10_000)},
        "1 MB in env_flags": {"env_flags": a.OK_ENV | {"webgl_renderer": big}},
        "2 MB unknown field": {"padding": big + big},
    }
    results = {}
    for label, changes in cases.items():
        results[label] = a.api_verify(
            a.ask_to_join(community, a.new_user(fake)), **changes
        ).status
    link = a.ask_to_join(community, a.new_user(fake))
    results["1 MB visitor_id at precheck"] = a.precheck(
        link, a.Device(), visitor_id=big
    ).status_code
    expected = dict.fromkeys(results, 413)  # over the body cap
    link = a.ask_to_join(community, a.new_user(fake))
    results["129-character visitor_id"] = a.precheck(
        link, a.Device(), visitor_id="v" * 129
    ).status_code
    results["513-character renderer"] = a.api_verify(
        a.ask_to_join(community, a.new_user(fake)),
        env_flags=a.OK_ENV | {"webgl_renderer": "r" * 513},
    ).status
    expected |= {"129-character visitor_id": 422, "513-character renderer": 422}
    wrong = {label: (status, expected[label]) for label, status in results.items()
             if status != expected[label]}
    assert not wrong, f"X6: wrong status (got, wanted): {wrong}"
    assert "Traceback" not in app.log_text()


def test_x7_headless_browser(app, fake, playwright_instance):
    community = a.install(fake)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    browser = playwright_instance.chromium.launch()
    try:
        context = browser.new_context()
        script = harness.FINGERPRINT_JS.read_bytes()
        context.route(
            "**/*",
            lambda route: route.continue_() if route.request.url.startswith(app.url + "/")
            else route.fulfill(status=200, content_type="application/javascript", body=script)
            if route.request.url.startswith(harness.FINGERPRINT_URL_PREFIX)
            else route.abort(),
        )
        visit = a.verify_in(context, link, a.DESKTOP, harness.Persona())
    finally:
        browser.close()
    flags = visit.sent["env_flags"]
    assert flags["webdriver"] or flags["headless_ua"], f"not an automated browser: {flags}"
    a.assert_outcome(community, user, "HOLD", f"X7/R9a, flags {flags}")


@pytest.mark.parametrize("kind", ["constant-timing", "under-3-seconds"])
def test_x8_scripted_typing(kind, app, fake):
    community = a.install(fake)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    device = a.Device()
    checked = a.precheck(link, device).json()
    gap, hold = (150.0, 70.0) if kind == "constant-timing" else (None, 2.0)
    events, up = [], 0.0
    for index, char in enumerate(checked["sentence"]):
        down = index * gap if gap else sum(3 + (i * 7) % 11 for i in range(index))
        events.append({"key": char, "down": down, "up": down + hold,
                       "flight": down - up if index else 0})
        up = down + hold
    payload = a.submit_payload(link, device, checked, keystrokes=events)
    a.wait_out_minimum(a.time.monotonic())  # the timings in the payload are the only sign
    response = a.post(app.url, "/api/verify/submit", payload, address=device.address)
    a.assert_outcome(community, user, "HOLD", f"X8/R9c {kind} (HTTP {response.text})")


@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_r9c_submit_within_3_seconds(preset, app, fake):
    """Plausible client timings, but the server saw the form come back too soon."""
    community = a.install(fake, preset=preset)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    started = a.time.monotonic()
    answer = a.api_verify(link, a.Device(), pace=False)
    elapsed = a.time.monotonic() - started
    assert elapsed < a.MIN_VERIFY_SECONDS, f"the machine was too slow for this row: {elapsed:.1f}s"
    expected = "DENY" if preset == "strict" else "HOLD"
    a.assert_outcome(community, user, expected, f"R9c by the server clock ({answer})")


def _replayed(events: list[dict], how: str) -> list[dict]:
    """A recorded sample sent again: as it is, faster, or changed a little at random."""
    if how in ("exact", "other-device-type"):
        return events
    if how == "without-flight":
        return [{k: v for k, v in e.items() if k != "flight"} for e in events]
    if how == "as-input-events":
        downs = [e["down"] for e in events]
        return [
            {"key": "input", "down": down, "up": down, "flight": down - previous}
            for previous, down in zip([0.0, *downs], downs, strict=False)
        ]
    if how == "faster":
        return [{**e, **{k: e[k] / 1.25 for k in ("down", "up", "flight")}} for e in events]
    rng = random.Random(5)
    changed, down = [], 0.0
    for index, event in enumerate(events):
        if index:
            down += (event["down"] - events[index - 1]["down"]) * rng.uniform(0.95, 1.05)
        flight = event["flight"] * rng.uniform(0.95, 1.05)
        up = down + event["up"] - event["down"]
        changed.append({**event, "down": down, "up": up, "flight": flight})
    return changed


@pytest.mark.parametrize(
    "how",
    ["exact", "faster", "jittered", "other-device-type", "without-flight", "as-input-events"],
)
@pytest.mark.parametrize("preset", ["open", "balanced", "strict"])
def test_e13_replayed_typing_sample(preset, how, app, fake):
    """R9d: the first account is judged on its own, every later one is held."""
    community = a.install(fake, preset=preset)
    sample = a.key_events(a.precheck(
        a.ask_to_join(community, a.new_user(fake)), a.Device()
    ).json()["sentence"], seed=4242)
    first, answer = a.join_by_api(community, keystrokes=sample)
    a.assert_outcome(community, first, "ADMIT", f"the first account ({answer})")
    changes = {"keystrokes": _replayed(sample, how)}
    if how == "other-device-type":
        changes |= {"device_type": "mobile", "capture_method": "input_timing"}
    if how == "as-input-events":
        changes |= {"capture_method": "input_timing"}
    for name in ("Sam", "Kim"):
        user, answer = a.join_by_api(community, first_name=name, **changes)
        a.assert_outcome(community, user, "HOLD", f"R9d {how} at {preset}, {name} ({answer})")


@pytest.mark.parametrize("timing", ["negative-flight", "up-before-down", "down-goes-back"])
def test_impossible_timings_are_refused(timing, app, fake):
    """The page reads one rising clock, so it cannot send these."""
    community = a.install(fake)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    device = a.Device()
    checked = a.precheck(link, device).json()
    events = a.key_events(checked["sentence"])
    if timing == "negative-flight":
        events[5]["flight"] = -1.0
    elif timing == "up-before-down":
        events[5]["up"] = events[5]["down"] - 1
    else:
        events[5]["down"] = events[4]["down"] - 1
    payload = a.submit_payload(link, device, checked, keystrokes=events)
    a.wait_out_minimum(a.time.monotonic())
    response = a.post(app.url, "/api/verify/submit", payload, address=device.address)
    assert response.status_code == 422, f"{timing}: {response.status_code} {response.text[:300]}"
    a.settle(fake)
    assert fake.member(community.protected, user)["status"] != "member"
    assert user in fake.pending_requests(community.protected)


def test_x9_pasted_sentence(app, fake, web):
    community = a.install(fake)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    page = web.context(link, a.DESKTOP).new_page()
    assert a.open_link(page, link) == "form"
    prevented = page.evaluate(
        "() => !document.querySelector('#typed').dispatchEvent("
        "new ClipboardEvent('paste', {cancelable: true, bubbles: true}))"
    )
    assert prevented, "the page let a paste through"
    assert "type the sentence manually" in page.inner_text("#match-hint")
    answer = a.api_verify(a.ask_to_join(community, a.new_user(fake)), keystrokes=[])
    assert (answer.status, answer.detail) == (400, "typing_required"), answer


@pytest.mark.parametrize("banned_id_at", ["submit", "precheck"])
def test_x10_visitor_id_swapped(banned_id_at, app, fake):
    community = a.install(fake)
    _, villain = a.banned_by_api(community)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    clean = a.uuid.uuid4().hex
    token = str(a.uuid.uuid4())
    if banned_id_at == "submit":
        device = a.Device(visitor_id=clean, device_token=token, address=villain.address)
        checked = a.precheck(link, device).json()
        swapped = villain.visitor_id
    else:
        neutral = a.Device(device_token=token)
        checked = a.precheck(link, neutral, visitor_id=villain.visitor_id).json()
        device = a.Device(visitor_id=clean, device_token=token, address=villain.address)
        swapped = clean
    assert checked["allowed"], checked
    payload = a.submit_payload(link, device, checked, visitor_id=swapped)
    response = a.post(app.url, "/api/verify/submit", payload, address=device.address)
    a.assert_outcome(community, user, "DENY", f"X10, banned id at {banned_id_at} ({response.text})")


def test_x11_banned_device_opens_another_users_link(app, fake, web):
    community = a.install(fake)
    banned = a.banned_in_browser(community, web)
    victim = a.new_user(fake, "Vic")
    link = a.ask_to_join(community, victim)
    visit = a.verify_in(banned.context, link, a.DESKTOP, harness.Persona())
    a.assert_outcome(community, victim, "DENY", f"X11, banned browser ({visit.shown})")


def test_x12_non_admin_presses_admin_buttons(app, fake):
    community = a.install(fake)
    held = _held(community)
    mallory = a.new_user(fake, "Mallory")
    fake.set_member(community.alerts, mallory, by_user_id=community.admin, status="member")
    chat, protected, alerts = community.protected, community.protected, community.alerts
    short = f"{chat}_{held}"
    real = [f"permit_{short}", f"deny_{short}", f"details_{short}"]
    forged = [
        f"approve_{short}", f"ban_{short}", f"ban_sev_high_0_{short}",
        f"ban_cat_spam_{short}",
        f"chatsetup_channel_{protected}", f"chatsetup_ops_{alerts}",
        f"chatsetup_log_{community.log}", f"chatsetup_skip_{alerts}",
    ]
    # In a group the bot gives a stranger the silent acknowledgement and nothing else.
    a.settle(fake)
    before = len(fake.messages(alerts))
    answered = {}
    for data in real + forged + [f"setup_rm_{protected}"]:
        said, calls = len(fake.messages(alerts)), len(fake.calls())
        fake.press(mallory, data, chat_id=alerts, forged=data not in real)
        fake.wait_for(f"the press of {data} to be acknowledged", lambda since=calls: any(
            c["method"] == "answerCallbackQuery" for c in fake.calls()[since:]))
        answered[data] = [m.text for m in fake.messages(alerts)[said:]]
    a.settle(fake)
    wrong = {d: t for d, t in answered.items() if t}
    assert not wrong, f"X12: a non-admin got a reply in the group: {wrong}"
    assert len(fake.messages(alerts)) == before, fake.messages(alerts)[-1].text
    a.assert_outcome(community, held, "HOLD", "X12: nothing may change")
    assert _held(community), "the install no longer works after the presses"


def test_x14_admin_api_without_the_key(start_app):
    app = start_app()
    calls = [
        ("GET", "/api/admin/bans", None),
        ("GET", "/api/admin/appeals", None),
        ("POST", "/api/admin/appeals", {"telegram_user_id": 1}),
        ("POST", "/api/admin/unban", {"telegram_user_id": 1}),
        ("POST", "/api/admin/reverify", {"telegram_user_id": 1}),
        ("POST", "/api/internal/ban", {"telegram_user_id": 1}),
    ]
    wrong = []
    for method, path, body in calls:
        for headers in ({}, {"x-admin-key": "wrong"}):
            status = a.httpx.request(
                method, app.url + path, json=body, headers=headers, trust_env=False
            ).status_code
            if status not in (401, 403):
                wrong.append((method, path, headers, status))
    assert not wrong, wrong


def test_x17_stranger_sends_start(app, fake, row_name):
    first = a.install(fake, title="Harbor Readers")
    other = a.install(fake, title="Cedar Club", admin_name="Robin", short="Cedar")
    stranger = a.new_user(fake, "Stranger")
    before = {c: len(fake.messages(c)) for com in (first, other) for c in (com.alerts, com.log)}
    for command in ("/start", "/verify"):
        count = len(fake.messages(stranger))
        fake.send(stranger, command)
        a.wait_new(fake, stranger, count)
    said = [
        (m.text, [b["text"] for row in (m.reply_markup or {}).get("inline_keyboard", [])
                  for b in row], m.buttons)
        for m in fake.messages(stranger)
    ]
    assert before == {c: len(fake.messages(c)) for c in before}, "a stranger raised an alert"
    buttons = said[-1][2]
    if buttons:
        # Not part of X17's wording: what the admins see if the stranger goes on.
        count = len(fake.messages(stranger))
        fake.press(stranger, buttons[0], chat_id=stranger)
        link = a.wait_new(fake, stranger, count).text.split()[-1]
        a.api_verify(link)
        noise = [m.text for c in before for m in fake.messages(c)[before[c]:]]
        a.observe(row_name, f"a stranger who never asked to join picks a listed chat and "
                  f"verifies; the admins then get: {noise}")
    text = str(said)
    assert "Harbor Readers" not in text and "Cedar Club" not in text, (
        f"X17: a stranger is shown other communities' chats: {said}"
    )


HOSTILE = "_*[x](y)<b>&amp;</b>`~ "
HOSTILE_TITLE = (HOSTILE + "T" * 255)[:255]
HOSTILE_NAME = '[tap](http://evil.example) <a href="http://evil.example">me</a> _*`&'


@pytest.mark.parametrize("chat_type", ["supergroup", "channel"])
def test_x18_hostile_titles_and_names(chat_type, app, fake):
    community = a.install(fake, chat_type, title=HOSTILE_TITLE, short=HOSTILE[:22])
    fake.send(community.admin, "/setup")
    fake.wait_for_message(community.admin, "Current setup")
    device = a.Device()
    user, answer = a.join_by_api(community, device, first_name=HOSTILE_NAME)
    invite = fake.messages(user)[0]
    assert HOSTILE_TITLE in invite.text, f"the title was altered: {invite.text!r}"
    assert [link.startswith(app.url) for link in invite.links] == [True], invite.links
    second, answer = a.join_by_api(community, device, first_name=HOSTILE_NAME)
    a.assert_outcome(community, second, "HOLD", f"X18 hold ({answer})")
    details = a.press_and_wait(
        fake, community.admin, f"details_{community.protected}_{second}", "User ID",
        chat_id=community.alerts,
    )
    assert HOSTILE_NAME in details.text, details.text
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{second}", "Approved",
        chat_id=community.alerts,
    )
    failed = [(c["method"], c["description"]) for c in fake.calls() if not c["ok"]]
    assert not failed, failed
    chats = (community.admin, community.alerts, community.log, user, second)
    injected = [
        e for chat in chats for m in fake.messages(chat) for e in m.entities
        if "evil" in e.get("url", "")
    ]
    assert not injected, injected


def _lose(community, what: str) -> None:
    fake = community.fake
    if what == "bot-removed":
        fake.set_bot(community.protected, by_user_id=community.admin, status="kicked")
        fake.wait_for(
            "the bot to read that it was removed",
            lambda: fake._call("GET", "/status")["queued_updates"] == 0,
        )
        return
    gone = "can_invite_users" if what == "invite" else "can_restrict_members"  # "Ban Users"
    rights = tuple(r for r in a.rights_for(community.chat_type) if r != gone)
    fake.set_bot(community.protected, by_user_id=community.admin, rights=rights)


@pytest.mark.parametrize("when", ["before-the-page", "while-typing"])
def test_x19_bot_loses_a_right_mid_flow(when, app, fake, row_name):
    community = a.install(fake)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    if when == "before-the-page":
        _lose(community, "invite")
        answer = a.api_verify(link)
    else:
        answer = a.api_verify(link, between=lambda: _lose(community, "invite"))
    a.settle(fake)
    a.observe(row_name, f"{when}: page decision {answer.decision!r}, DMs "
              f"{a.dms(fake, user)[1:]!r}, alerts "
              f"{[m.text for m in a.alerts_about(community, user)]!r}")
    state = a.describe(community, user)
    told_in = [t for t in a.dms(fake, user) if "you're in" in t.lower() or "you are in" in t.lower()]
    assert not told_in, f"X19: told {told_in} while not in the chat. {state}"
    assert answer.decision == "pending", f"X19: the page was told {answer}. {state}"
    assert a.told_not_let_in(a.dms(fake, user)[-1]), f"X19: {state}"
    cards = [m for m in a.alerts_about(community, user)
             if f"permit_{community.protected}_{user}" in m.buttons]
    assert cards, f"X19: the admins were not told what to tap. {state}"
    fake.set_bot(community.protected, by_user_id=community.admin,
                 rights=a.rights_for(community.chat_type))
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{user}", "Approved",
        chat_id=community.alerts,
    )
    assert fake.member(community.protected, user)["status"] == "member", state


def test_x19_lost_ban_right_does_not_stop_admissions(app, fake):
    community = a.install(fake)
    link_user = a.new_user(fake)
    link = a.ask_to_join(community, link_user)
    _lose(community, "ban")
    device = a.Device()
    user, answer = a.join_by_api(community, device, first_name=a.NOTED_NAME)
    a.assert_outcome(community, user, "ADMIT+NOTE", f"X19, no Ban Users right ({answer})")
    a.assert_outcome(community, link_user, "ADMIT", f"({a.api_verify(link, a.Device())})")
    a.press_and_wait(
        fake, community.admin, f"ban_{community.protected}_{user}", "choose category",
        chat_id=community.alerts,
    )
    a.press_and_wait(
        fake, community.admin, a.offered(fake, community.alerts, "ban_cat_spam_"),
        "choose severity", chat_id=community.alerts,
    )
    last = a.offered(fake, community.alerts, "ban_sev_high_")
    before = len(fake.messages(community.alerts))
    calls = len(fake.calls())
    a.press(fake, community.admin, last, chat_id=community.alerts)
    fake.wait_for("the bot to try the ban", lambda: any(
        c["method"] == "banChatMember" for c in fake.calls()[calls:]))
    a.settle(fake, quiet=2)
    replies = [m.text for m in fake.messages(community.alerts)[before:]]
    told = (
        f'Ban recorded. I could not remove them from "{community.title}" because Ban Users '
        "is turned off for me. Turn it on (open the chat, tap its name, tap Administrators, "
        "tap me) and tap the button again, or remove them by hand."
    )
    assert told in replies, (
        f"the ban failed for want of the Ban Users switch and the admin was told: {replies}"
    )
    assert not [t for t in replies if "permanently banned" in t], replies
    assert fake.member(community.protected, user)["status"] == "member"
    # The ban was recorded: a new account on the same device is not let in.
    second, answer = a.join_by_api(community, device, first_name="Sam")
    a.settle(fake)
    assert answer.decision != "approve", answer
    assert fake.member(community.protected, second)["status"] != "member"
    # "tap the button again": with the right back, the same button removes the person.
    fake.set_bot(community.protected, by_user_id=community.admin,
                 rights=a.rights_for(community.chat_type))
    a.settle(fake)
    since = len(fake.messages(community.alerts))
    a.press(fake, community.admin, last, chat_id=community.alerts)
    a.settle(fake, quiet=2)
    said = [m.text for m in fake.messages(community.alerts)[since:]]
    assert fake.member(community.protected, user)["status"] == "kicked", (
        f"a second tap did not remove them, the admin read {said}"
    )


@pytest.mark.parametrize("when", ["before-the-page", "while-typing"])
def test_x19b_bot_removed_mid_flow(when, app, fake, row_name):
    other = a.install(fake, title="Cedar Club", admin_name="Robin", short="Cedar")
    community = a.install(fake)
    user = a.new_user(fake)
    link = a.ask_to_join(community, user)
    a.settle(fake)
    theirs = (other.alerts, other.log, other.admin)
    their_count = [len(fake.messages(chat)) for chat in theirs]
    installer = len(fake.messages(community.admin))

    def remove() -> None:
        _lose(community, "bot-removed")

    if when == "before-the-page":
        remove()
        answer = a.api_verify(link)
    else:
        answer = a.api_verify(link, between=remove)
    a.settle(fake)
    told = [m.text for m in fake.messages(community.admin)[installer:]]
    a.observe(row_name, f"page decision {answer.decision!r}, DMs {a.dms(fake, user)[1:]!r}, "
              f"installer reads {told!r}")
    state = a.describe(community, user)
    assert answer.decision != "approve", f"X19b: {answer}. {state}"
    assert "could not be completed" in a.dms(fake, user)[-1].lower(), f"X19b: {a.dms(fake, user)}"
    assert len(told) == 1 and "removed" in told[0].lower(), (
        f"X19b: the installer should be told once, in private, that the bot was removed: {told}"
    )
    assert "joiners" in told[0].lower() or "no longer" in told[0].lower(), f"X19b: {told[0]!r}"
    elsewhere = [
        [m.text for m in fake.messages(chat)[count:]]
        for chat, count in zip(theirs, their_count, strict=True)
    ]
    assert elsewhere == [[], [], []], f"X19b: reached the other community: {elsewhere}"


def test_x19_right_lost_before_admin_approves(app, fake, row_name):
    community = a.install(fake)
    held = _held(community)
    _lose(community, "invite")
    reply = a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{held}", "Could not admit",
        chat_id=community.alerts,
    )
    assert a.INVITE_RIGHT in reply.text, reply.text
    assert held in fake.pending_requests(community.protected)
    a.observe(row_name, f"approve without the right: admin reads {reply.text!r}; the user's "
              f"DMs are {a.dms(fake, held)[1:]!r}")
    assert a.told_not_let_in(a.dms(fake, held)[-1]), a.dms(fake, held)
    fake.set_bot(community.protected, by_user_id=community.admin,
                 rights=a.rights_for(community.chat_type))
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{held}", "Approved",
        chat_id=community.alerts,
    )
    assert fake.member(community.protected, held)["status"] == "member"


def test_x20_restart_then_same_link(app, fake):
    """Restarts between the precheck and the submit, then again before the admin's answer."""
    community = a.install(fake)
    device = a.Device()
    first, answer = a.join_by_api(community, device)
    second = a.new_user(fake, "Sam")
    answer = a.api_verify(a.ask_to_join(community, second), device, between=app.restart)
    a.assert_outcome(community, second, "HOLD", f"X20, restart while typing ({answer})")
    app.restart()
    a.press_and_wait(
        fake, community.admin, f"permit_{community.protected}_{second}", "Approved",
        chat_id=community.alerts,
    )
    assert fake.member(community.protected, second)["status"] == "member"
