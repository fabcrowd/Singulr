"""Raids, flood limits and the private-alert limit: nobody may be lost."""

from __future__ import annotations

import pytest

import actions as a

pytestmark = pytest.mark.e2e

RAIDERS = 25
# The app keeps its own sends to a group under Telegram's limit, so allow minutes.
SLOW = 120


def _automated(community, number: int) -> int:
    """A joiner the page reports as a driven browser: held by R9a."""
    user, answer = a.join_by_api(
        community, a.Device(), first_name=f"Raider{number}",
        env_flags=a.OK_ENV | {"webdriver": True},
    )
    assert answer.decision == "pending", answer
    return user


def _permits(fake, chat: int, since: int = 0) -> list[str]:
    return [
        data for m in fake.messages(chat)[since:] for data in m.buttons
        if data.startswith("permit_")
    ]


def test_raid_ten_cards_then_one_digest(app, fake):
    community = a.install(fake)
    raiders = [_automated(community, n) for n in range(RAIDERS)]
    over = RAIDERS - 10

    def digests():
        return [m for m in fake.messages(community.alerts) if "/held" in m.text]

    fake.wait_for(
        f"one digest counting {over}; {[m.text for m in digests()]}",
        lambda: [m.text.split()[0] for m in digests()] == [str(over)], timeout=SLOW,
    )
    assert len(_permits(fake, community.alerts)) == 10
    assert set(raiders) <= set(fake.pending_requests(community.protected)), "a raider got in"

    # The admin works through /held in private, ten at a time, until nobody is left.
    seen: list[str] = []
    for _ in range(4):
        since = len(fake.messages(community.admin))
        fake.send(community.admin, "/held")
        end = fake.wait_for(
            "the end of the /held page",
            lambda: next(
                (m.text for m in fake.messages(community.admin)[since:]
                 if "held. Decide these" in m.text or "everyone who is held" in m.text
                 or "Nobody is held" in m.text),
                None,
            ),
            timeout=SLOW,
        )
        if "Nobody is held" in end:
            break
        page = _permits(fake, community.admin, since)
        assert 0 < len(page) <= 10, page
        seen += page
        for data in page:
            user = int(data.rsplit("_", 1)[1])
            fake.press(community.admin, data, chat_id=community.admin)
            fake.wait_for(
                f"{user} to be let in",
                lambda u=user: fake.member(community.protected, u)["status"] == "member",
                timeout=SLOW,
            )
    assert sorted(int(d.rsplit("_", 1)[1]) for d in seen) == sorted(raiders), "somebody was lost"
    assert fake.pending_requests(community.protected) == []


def test_card_arrives_after_telegrams_flood_answer(app, fake):
    community = a.install(fake)
    fake.flood(community.alerts)
    user = _automated(community, 0)
    a.assert_outcome(community, user, "HOLD", "the card is sent again after 429")
    codes = [
        c.get("error_code", 200) for c in fake.calls()
        if c["method"] == "sendMessage" and c["params"]["chat_id"] == community.alerts
        and "PENDING REVIEW" in c["params"]["text"]
    ]
    assert codes == [429, 200], codes


def test_link_not_sent_alerts_are_never_limited(app, fake):
    community = a.install(fake, alerts_chat=False)
    users = [a.new_user(fake, f"Eager{n}") for n in range(5)]
    for user in users:
        fake.block(user)  # the link cannot be delivered
        assert a.request_join(community, user)

    def told() -> list[int]:
        texts = [m.text for m in fake.messages(community.admin) if "LINK NOT SENT" in m.text.upper()
                 or "could not send" in m.text.lower()]
        return [u for u in users if any(str(u) in t for t in texts)]

    try:
        fake.wait_for("five alerts", lambda: told() == users, timeout=SLOW)
    except AssertionError:
        raise AssertionError(
            f"'link not sent' alerts for {told()} of {users}. Admin DM: "
            f"{[m.text[:90] for m in fake.messages(community.admin)[-8:]]}; log chat: "
            f"{[m.text[:90] for m in fake.messages(community.log)[-8:]]}; join requests "
            f"left: {fake.pending_requests(community.protected)}"
        ) from None


def test_informational_alerts_over_the_limit_go_to_the_log_chat(app, fake):
    community = a.install(fake, alerts_chat=False)
    noted = [a.join_by_api(community, a.Device(), first_name=a.NOTED_NAME)[0] for _ in range(5)]

    def notes(chat: int) -> list[int]:
        return [
            u for u in noted
            if any("ELEVATED RISK" in m.text and str(u) in m.text for m in fake.messages(chat))
        ]

    fake.wait_for(
        f"five notes; admin {notes(community.admin)}, log {notes(community.log)}",
        lambda: len(notes(community.admin)) == 3 and len(notes(community.log)) == 2,
        timeout=30,
    )


def test_ban_learned_from_telegram_can_be_finished_with_the_button(app, fake):
    community = a.install(fake)
    user, _ = a.join_by_api(community, a.Device(), first_name=a.NOTED_NAME)
    a.assert_outcome(community, user, "ADMIT+NOTE", "setup")
    fake.set_member(community.protected, user, by_user_id=community.admin, status="kicked")
    a.press_and_wait(
        fake, community.admin, f"ban_{community.protected}_{user}", "choose category",
        chat_id=community.alerts,
    )
    a.press_and_wait(
        fake, community.admin, a.offered(fake, community.alerts, "ban_cat_spam_"),
        "choose severity", chat_id=community.alerts,
    )
    a.press_and_wait(
        fake, community.admin, a.offered(fake, community.alerts, "ban_sev_high_"),
        "permanently banned", chat_id=community.alerts,
    )
