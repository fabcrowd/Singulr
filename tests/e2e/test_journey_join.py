"""Journey: an admin installs the bot, a person asks to join and becomes a member.

Nothing is seeded: the community is set up through the bot's own buttons and wizard.
"""

from __future__ import annotations

import pytest

import harness
from fake_telegram.client import FakeTelegramClient

pytestmark = pytest.mark.e2e

CHAT_TYPES = {"join_supergroup": "supergroup", "join_channel": "channel"}
# Question order of the /security wizard: the recommended or default answer to each.
WIZARD_ANSWERS = (
    "sec_preset_balanced", "sec_evasion_high_only", "sec_ops_admin", "sec_net_read_write",
    "sec_cat_done", "sec_ib_done", "sec_soc_done", "sec_auto_pending", "sec_confirm_yes",
)


def _press(fake: FakeTelegramClient, user_id: int, data: str) -> None:
    fake.wait_for(
        f"button {data}",
        lambda: any(data in m.buttons for m in fake.messages(user_id)),
    )
    fake.press(user_id, data, chat_id=user_id)


def _install(fake: FakeTelegramClient, chat_type: str) -> tuple[int, int, int, int]:
    """Do what an admin does; return (admin, protected chat, alerts group, log chat)."""
    admin = fake.create_user("Morgan", username="morgan_admin", language_code="en")
    fake.send(admin, "/start")
    fake.wait_for_message(admin, "Install Singulr on your channel")

    protected = fake.create_chat(chat_type, "Harbor Readers", owner_id=admin)
    rights = ("can_invite_users", "can_restrict_members", "can_delete_messages")
    if chat_type == "channel":
        rights += ("can_post_messages",)
    fake.set_bot(protected, by_user_id=admin, rights=rights)
    _press(fake, admin, f"chatsetup_channel_{protected}")
    fake.wait_for_message(admin, "registered as your protected channel")

    alerts = fake.create_chat("supergroup", "Harbor Staff", owner_id=admin)
    fake.set_bot(alerts, by_user_id=admin)
    _press(fake, admin, f"chatsetup_ops_{alerts}")
    fake.wait_for_message(admin, "set as Admin alerts group")

    log = fake.create_chat("channel", "Harbor Audit", owner_id=admin)
    fake.set_bot(log, by_user_id=admin, rights=("can_post_messages",))
    _press(fake, admin, f"chatsetup_log_{log}")
    fake.wait_for_message(admin, "set as Log chat")

    for answer in WIZARD_ANSWERS:
        _press(fake, admin, answer)
    fake.wait_for_message(admin, "Security settings saved")
    return admin, protected, alerts, log


@pytest.mark.parametrize("profile", harness.PROFILES.values(), ids=harness.PROFILES.keys())
@pytest.mark.parametrize("journey", CHAT_TYPES)
def test_join_request_to_member(journey, profile, app, fake, browsers, playwright_instance):
    chat_type = CHAT_TYPES[journey]
    persona = harness.Persona()
    _, protected, alerts, log = _install(fake, chat_type)

    user = fake.create_user(
        persona.first_name,
        username=persona.username,
        language_code=persona.language_code,
        has_photo=persona.has_photo,
    )
    assert fake.request_to_join(protected, user), "the bot was not told about the request"
    invite = fake.wait_for_message(user, "Finish joining")
    assert "Harbor Readers" in invite.text
    assert len(invite.links) == 1
    link = invite.links[0]
    assert link.startswith(f"{app.url}/verify?token="), link

    before = fake.member(protected, user)
    if chat_type == "supergroup":
        assert (before["status"], before["is_member"]) == ("restricted", False)
    else:
        assert before["status"] == "left"
    assert fake.pending_requests(protected) == [user]

    context = harness.new_context(
        browsers(profile.engine), playwright_instance, profile, persona, app.url
    )
    try:
        page = context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        submits: list[dict] = []
        page.on(
            "request",
            lambda r: submits.append(r.post_data_json)
            if r.url.endswith("/api/verify/submit")
            else None,
        )
        page.goto(link)
        page.wait_for_selector("#form:not(.hidden)", timeout=30_000)
        page.check("#privacy")
        sentence = page.inner_text("#sentence").strip().strip('"')
        harness.type_sentence(page, profile, harness.typing_delays(sentence, persona), sentence)
        page.wait_for_selector("#submit:not([disabled])")
        page.click("#submit")
        page.wait_for_selector(
            "#success:not(.hidden), #pending:not(.hidden), #blocked:not(.hidden)",
            timeout=30_000,
        )
        shown = page.evaluate("document.querySelector('.state:not(.hidden)').id")
    finally:
        context.close()

    assert not page_errors, page_errors
    assert len(submits) == 1
    body = submits[0]
    assert body["capture_method"] == ("input_timing" if profile.mobile else "key_events")
    assert body["device_type"] == ("mobile" if profile.mobile else "desktop")
    assert not body["visitor_id"].startswith("fb_"), "FingerprintJS did not run"
    assert body["env_flags"]["webdriver"] is False
    assert body["env_flags"]["headless_ua"] is False

    admin_alerts = [m.text for m in fake.messages(alerts)]
    audit = [m.text for m in fake.messages(log)]
    assert shown == "success", f"page showed {shown!r}; alerts={admin_alerts}; log={audit}"
    assert admin_alerts == [], "an admission asks nothing of the admins"
    assert audit == [f"\u2705 VERIFIED\n\nUser {user} verified successfully."]

    # The invite, then the admitted DM. It is sent before the request is approved, while
    # Telegram still lets the bot write to someone who never pressed Start.
    received = fake.messages(user)
    assert len(received) == 2, [m.text for m in received]
    assert received[0].message_id == invite.message_id
    assert "You're in!" in received[1].text, received[1].text
    refused = [
        (c["method"], c["rule_id"], c["params"].get("chat_id"))
        for c in fake.calls()
        if not c["ok"]
    ]
    assert refused == []
    if chat_type == "channel":
        assert not [c for c in fake.calls() if c["method"] == "restrictChatMember"]

    assert fake.pending_requests(protected) == []
    assert fake.unknown_calls() == []
    member = fake.member(protected, user)
    missing = sorted(k for k, v in member.items() if k.startswith("can_") and v is False)
    assert member["status"] == "member", (
        f"verified user is left {member['status']!r} in the {chat_type}; "
        f"is_member={member.get('is_member')}; permissions still off: {missing}"
    )
