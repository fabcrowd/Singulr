"""Suite B: an admin installs the bot by reading only what the bot says.

Every bot message of the journey goes to cache/e2e/admin_install_transcript.txt. The first
joiner comes through the invite link the bot made.
"""

from __future__ import annotations

import time

import pytest

import actions as a
import report

pytestmark = pytest.mark.e2e

TITLE = "Harbor Readers"


def _assert_registered_only(done: str) -> None:
    """A tap without the invite right: registered, not "protected", and the link promised."""
    assert done.startswith(
        f'"{TITLE}" is registered. One step is left before I can protect it.'
    ), done
    assert "I could not make the invite link" in done and "now protected" not in done, done
    assert "When that is done I will send you the invite link here." in done, done


class Admin:
    def __init__(self, fake, chat_type: str) -> None:
        self.fake = fake
        self.chat_type = chat_type
        self.user = fake.create_user("Morgan", username="morgan_admin", language_code="en")
        self.chats = {self.user: "DM with the admin"}
        self.lines: list[str] = []
        self.heard: list[str] = []
        self._seen: set[tuple[int, int, str]] = set()

    def note(self, action: str) -> None:
        self.record()
        self.lines.append(f"\n> admin: {action}")

    def record(self) -> None:
        for chat, name in self.chats.items():
            for m in self.fake.messages(chat):
                key = (chat, m.message_id, m.text)
                if key in self._seen:
                    continue
                self._seen.add(key)
                rows = (m.reply_markup or {}).get("inline_keyboard", [])
                labels = " ".join(f"[{b['text']}]" for row in rows for b in row)
                edited = " (edited)" if m.edits else ""
                self.lines.append(f"bot in {name}{edited}: {m.text}" + (
                    f"\n    buttons: {labels}" if labels else ""))
                self.heard.append(m.text)

    def says(self, contains: str, *, after: int = 0) -> str:
        message = a.wait_new(self.fake, self.user, after, contains)
        self.record()
        return message.text

    def count(self) -> int:
        return len(self.fake.messages(self.user))

    def tap(self, label: str) -> int:
        """Press the newest button with this label; return how many messages there were."""
        def find():
            for m in reversed(self.fake.messages(self.user)):
                for row in (m.reply_markup or {}).get("inline_keyboard", []):
                    for button in row:
                        if label in button["text"]:
                            return button["callback_data"]
            return None

        data = self.fake.wait_for(f"a button labelled {label!r}", find)
        self.note(f"taps [{label}]")
        before = self.count()
        self.fake.press(self.user, data, chat_id=self.user)
        return before

    def command(self, text: str) -> int:
        self.note(f"sends {text}")
        before = self.count()
        self.fake.send(self.user, text)
        return before

    def add_bot(
        self,
        chat_type: str,
        title: str,
        rights: tuple[str, ...],
        status: str = "administrator",
        **chat_options,
    ) -> int:
        chat = self.fake.create_chat(chat_type, title, owner_id=self.user, **chat_options)
        self.chats[chat] = title
        how = "as a plain member" if status == "member" else f"with rights {list(rights)}"
        self.note(f"adds the bot to the {chat_type} {title!r} {how}")
        self.fake.set_bot(chat, by_user_id=self.user, status=status, rights=rights)
        return chat

    def rights_reports(self, after: int) -> list[str]:
        """The bot's messages to the admin since `after` that say a right is missing."""
        a.settle(self.fake)
        self.record()
        return [m.text for m in self.fake.messages(self.user)[after:] if "I am missing" in m.text]

    def install(self, rights: tuple[str, ...], **chat_options) -> tuple[int, str, str]:
        """One chat, one tap. Return (protected chat, the answer to the tap, the invite link)."""
        before = self.command("/start")
        guide = self.says("Install me in your chat", after=before)
        assert "Protect this chat" in guide and "That is all you need" in guide, guide
        assert a.INVITE_RIGHT in guide, guide

        before = self.count()
        protected = self.add_bot(self.chat_type, TITLE, rights, **chat_options)
        self.says("What is this chat for?", after=before)
        before = self.tap("Protect this chat")
        self.after_tap = before
        link = None
        if "can_invite_users" in rights:
            done = self.says("is now protected", after=before)
            found = a.LINK_IN_TEXT.search(done)
            assert found, f"one tap should end with a usable link: {done!r}"
            link = found.group()
        else:
            done = self.says("One step is left", after=before)
            _assert_registered_only(done)
        return protected, done, link

    def write(self, row: str) -> None:
        self.record()
        folder = report.CACHE / "transcripts"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{row}.txt").write_text(
            f"=== {row} ===\n" + "\n".join(self.lines) + "\n", encoding="utf-8"
        )


def _community(fake, admin: Admin, protected: int, link: str, alerts: int = 0) -> a.Community:
    return a.Community(
        fake, admin.chat_type, TITLE, admin.user, protected, alerts or admin.user, invite=link
    )


def _join_is_admitted(fake, admin: Admin, protected: int, link: str, alerts: int = 0) -> None:
    community = _community(fake, admin, protected, link, alerts)
    a.settle(fake)
    before = admin.count()
    user, answer = a.join_by_api(community)
    assert answer.decision == "approve", answer
    a.assert_outcome(community, user, "ADMIT", "the first joiner after install", since=before)
    assert admin.count() == before, "the admin's DM got a message for an ordinary join"


def _hold_reaches(fake, admin: Admin, protected: int, link: str, alerts: int = 0) -> None:
    """A second account on the first one's device: the card arrives where decisions go."""
    community = _community(fake, admin, protected, link, alerts)
    device = a.Device()
    a.join_by_api(community, device)
    a.settle(fake)
    since = len(fake.messages(community.alerts))
    second, answer = a.join_by_api(community, device, first_name="Sam")
    a.assert_outcome(community, second, "HOLD", f"R6 ({answer})", since=since)
    a.press_and_wait(
        fake, admin.user, f"permit_{protected}_{second}", "Approved",
        chat_id=community.alerts,
    )
    assert fake.member(protected, second)["status"] == "member"


@pytest.mark.parametrize("chat_type", ["supergroup", "channel"])
def test_one_chat_install(chat_type, app, fake, row_name):
    admin = Admin(fake, chat_type)
    try:
        protected, done, link = admin.install(a.rights_for(chat_type))
        assert "comes to you here" in done, done
        assert "Still needed" not in done and "Setup complete" not in done, done
        a.settle(fake)
        admin.record()
        assert not [t for t in admin.heard if "Step 1 of" in t], "/security started by itself"
        assert not [t for t in admin.heard if "Warning:" in t or "I am missing" in t], admin.heard
        _join_is_admitted(fake, admin, protected, link)
        _hold_reaches(fake, admin, protected, link)
    finally:
        admin.write(row_name)


@pytest.mark.parametrize("chat_type", ["supergroup", "channel"])
def test_optional_chats_attached_afterwards(chat_type, app, fake, row_name):
    admin = Admin(fake, chat_type)
    try:
        protected, _, link = admin.install(a.rights_for(chat_type))
        before = admin.count()
        alerts = admin.add_bot("supergroup", "Harbor Staff", ())
        admin.says("Harbor Staff", after=before)
        before = admin.tap("Alerts group")
        said = admin.says("now go to", after=before)
        assert said == f"Alerts for {TITLE} now go to Harbor Staff.", said
        before = admin.count()
        log = admin.add_bot("channel", "Harbor Audit", ("can_post_messages",))
        admin.says("Harbor Audit", after=before)
        before = admin.tap("Log chat")
        said = admin.says("is now the log chat", after=before)
        assert said == f"Harbor Audit is now the log chat for {TITLE}.", said
        before = admin.command("/setup")
        status = admin.says("Current setup", after=before)
        assert "Harbor Staff" in status and "Harbor Audit" in status, status
        _hold_reaches(fake, admin, protected, link, alerts)
        a.settle(fake)
        assert [m for m in fake.messages(log) if "VERIFIED" in m.text], "nothing in the log chat"
    finally:
        admin.write(row_name)


@pytest.mark.parametrize("chat_type", ["supergroup", "channel"])
def test_security_on_demand(chat_type, app, fake, row_name):
    admin = Admin(fake, chat_type)
    try:
        protected, _, link = admin.install(a.rights_for(chat_type))
        admin.command("/security")
        admin.tap("Balanced")
        admin.tap("Share my bans")
        admin.tap("Continue")
        admin.says("Step 4 of 5. Automated browsers and typing scripts")
        admin.tap("Continue")
        admin.tap("Confirm")
        admin.says("Security settings saved")
        before = admin.command("/setup")
        status = admin.says("Current setup", after=before)
        assert "Level" in status, status
        a.settle(fake)
        admin.record()
        links = {found.group() for t in admin.heard for found in a.LINK_IN_TEXT.finditer(t)}
        assert links == {link}, f"the wizard should send no second link: {links}"
        _join_is_admitted(fake, admin, protected, link)
    finally:
        admin.write(row_name)


@pytest.mark.parametrize(
    ("chat_type", "right", "words"),
    [
        ("supergroup", "can_invite_users", "invite users"),
        ("channel", "can_invite_users", "invite users"),
        ("supergroup", "can_restrict_members", "ban users"),
    ],
    ids=["supergroup-no-invite", "channel-no-invite", "supergroup-no-restrict"],
)
def test_missing_right_is_reported(chat_type, right, words, app, fake, row_name):
    admin = Admin(fake, chat_type)
    rights = tuple(r for r in a.rights_for(chat_type) if r != right)
    try:
        protected, _, _ = admin.install(rights)
        # The install guide lists the rights for everyone; a report has to be its own message.
        admin.says("I am missing")
        reports = [
            t for t in admin.heard
            if "I am missing" in t and words in t.lower() and TITLE in t
        ]
        assert reports, f"added without {right} and no message said so: {admin.heard}"
        said = admin.rights_reports(admin.after_tap)
        assert len(said) == 1, f"after the tap the missing right is said once: {said}"
        if right == "can_invite_users":
            assert a.INVITE_RIGHT in said[0], said[0]
        before = admin.count()
        admin.note(f"turns on {right}")
        fake.set_bot(protected, by_user_id=admin.user, rights=a.rights_for(chat_type))
        if right == "can_invite_users":
            # The promised link comes by itself, once.
            done = admin.says("is now protected", after=before)
            a.settle(fake)
            linked = [
                m.text for m in fake.messages(admin.user) if a.LINK_IN_TEXT.search(m.text)
            ]
            assert linked == [done], f"one link in total: {linked}"
            link = a.LINK_IN_TEXT.search(done).group()
        before = admin.command("/setup")
        status = admin.says("Current setup", after=before)
        assert "I am missing" not in status, status
        if right != "can_invite_users":
            before = admin.tap("Get invite link")
            admin.says("Here is the invite link", after=before)
            link = a.invite_link(fake, admin.user, before)
        _join_is_admitted(fake, admin, protected, link)
    finally:
        admin.write(row_name)


@pytest.mark.parametrize(
    ("chat_type", "options", "words"),
    [
        ("channel", {"username": "harbor_public"}, "public channel"),
        ("supergroup", {"username": "harbor_public"}, "public group"),
        ("supergroup", {"username": "harbor_public", "join_by_request": True}, None),
    ],
    ids=["channel", "group-without-approval", "group-with-approval"],
)
def test_public_chat_warning(chat_type, options, words, app, fake, row_name):
    admin = Admin(fake, chat_type)
    try:
        admin.install(a.rights_for(chat_type), **options)
        if words:
            warning = admin.says("Warning:")
            assert words in warning and "@harbor_public" in warning, warning
        else:
            # A later command is answered only after the link and any warning are out.
            before = admin.command("/help")
            admin.says("Install me in your chat", after=before)
        a.settle(fake)
        admin.record()
        warnings = [t for t in admin.heard if "Warning:" in t]
        assert len(warnings) == (1 if words else 0), warnings
    finally:
        admin.write(row_name)


def test_right_turned_off_later_is_reported(app, fake, row_name):
    admin = Admin(fake, "supergroup")
    try:
        protected, _, _ = admin.install(a.rights_for("supergroup"))
        a.settle(fake)
        before = admin.count()
        admin.note("turns off Invite Users for the bot")
        fake.set_bot(protected, by_user_id=admin.user,
                     rights=("can_restrict_members", "can_delete_messages"))
        told = admin.says("I am missing", after=before)
        assert a.INVITE_RIGHT in told and TITLE in told, told
    finally:
        admin.write(row_name)


def test_one_admin_protects_two_groups(app, fake, row_name):
    admin = Admin(fake, "supergroup")
    other = "Harbor Writers"
    try:
        first, _, first_link = admin.install(a.rights_for("supergroup"))
        a.settle(fake)
        before = admin.count()
        second = admin.add_bot("supergroup", other, a.rights_for("supergroup"))
        question = admin.says("Protect this chat too", after=before)
        assert PROTECT_TOO in question, question
        before = admin.tap("Protect this chat too")
        done = admin.says("is now protected", after=before)
        assert other in done, done
        second_link = a.LINK_IN_TEXT.search(done).group()
        assert second_link != first_link

        chats = [
            a.Community(fake, "supergroup", title, admin.user, chat, admin.user, invite=link)
            for title, chat, link in ((TITLE, first, first_link), (other, second, second_link))
        ]
        # One person joins both, under a name that gets a note with a Ban button.
        device = a.Device()
        both = a.new_user(fake, a.NOTED_NAME)
        for community in chats:
            a.settle(fake)
            since = len(fake.messages(admin.user))
            _, answer = a.join_by_api(community, device, user=both)
            a.assert_outcome(
                community, both, "ADMIT+NOTE", f"join in {community.title} ({answer})",
                since=since,
            )
        for community in chats:
            phone = a.Device()
            _, answer = a.join_by_api(community, phone)
            assert answer.decision == "approve", answer
            a.settle(fake)
            since = len(fake.messages(admin.user))
            held, answer = a.join_by_api(community, phone, first_name="Sam")
            a.assert_outcome(community, held, "HOLD", f"R6 ({answer})", since=since)
            cards = [m.text for m in fake.messages(admin.user)[since:]]
            assert any(community.title in t for t in cards), cards

        a.ban_from_note(chats[0], both)
        a.settle(fake)
        assert fake.member(second, both)["status"] == "member", "the ban acted in the other chat"
        banned_in = {
            c["params"]["chat_id"] for c in fake.calls() if c["method"] == "banChatMember"
        }
        assert banned_in == {first}, banned_in

        before = admin.command("/setup")
        status = admin.says("Current setup", after=before)
        assert TITLE in status and other in status, status
    finally:
        admin.write(row_name)


UPGRADED = f'"{TITLE}" was upgraded by Telegram to a supergroup. It is still protected.'
IGNORE = "You can ignore my earlier question about this chat."
QUESTION_DELAY_SECONDS = 3  # UPGRADE_QUESTION_DELAY_SECONDS of singulr/bot/chat_setup.py
ADD_ADMIN = (
    f'Open "{TITLE}", tap its name, tap Edit, tap Administrators, tap Add Admin and pick me. '
    "Turn on what is named above and save."
)
MISSING = f"I am missing: {a.INVITE_RIGHT} and Ban Users."
PROTECT_TOO = "🛡 Protect this chat too: new members are checked before they get in"


def _protect_as_plain_member(admin: Admin) -> int:
    """The live start: an ordinary group, the bot a plain member, one tap, no link."""
    before = admin.command("/start")
    admin.says("Install me in your chat", after=before)
    before = admin.count()
    group = admin.add_bot("group", TITLE, (), status="member")
    admin.says("What is this chat for?", after=before)
    before = admin.tap("Protect this chat")
    done = admin.says("One step is left", after=before)
    _assert_registered_only(done)
    said = admin.rights_reports(before)
    assert len(said) == 1, f"after the tap the missing rights are said once: {said}"
    assert MISSING in said[0] and ADD_ADMIN in said[0], said[0]
    return group


def _promote(fake, admin: Admin, group: int, updates: tuple[str, ...]) -> int:
    admin.note(f"makes the bot an administrator; Telegram upgrades the group, sends {updates}")
    supergroup = fake.upgrade_group(
        group, by_user_id=admin.user, rights=a.rights_for("supergroup"), updates=updates
    )
    admin.chats[supergroup] = TITLE
    return supergroup


def _upgraded_end_state(
    fake, admin: Admin, group: int, supergroup: int, before: int
) -> None:
    """One notice with a working link, no question, one protected chat, then a real join."""
    notice = admin.says("It is still protected", after=before)
    # A role question is held back this long; a late one must not slip past the checks.
    time.sleep(QUESTION_DELAY_SECONDS + 1)
    a.settle(fake)
    admin.record()
    since = [m.text for m in fake.messages(admin.user)[before:]]
    assert notice.startswith(UPGRADED), notice
    assert IGNORE not in notice, notice
    assert len([t for t in since if "upgraded by Telegram" in t]) == 1, since
    questions = [t for t in since if "What role should" in t or "What is this chat for?" in t]
    assert not questions, f"no role question during an upgrade: {since}"
    linked = [m.text for m in fake.messages(admin.user) if a.LINK_IN_TEXT.search(m.text)]
    assert linked == [notice], f"one link in total: {linked}"
    link = a.LINK_IN_TEXT.search(notice).group()

    before = admin.command("/setup")
    status = admin.says("Current setup", after=before)
    assert status.count(TITLE) == 1 and "I am missing" not in status, status
    assert str(group) not in status, status
    assert not fake.messages(group) and not fake.messages(supergroup), "posted into the chat"

    admin.chat_type = "supergroup"
    _join_is_admitted(fake, admin, supergroup, link)


@pytest.mark.parametrize(
    "updates",
    [("to", "from", "member"), ("member", "to", "from"), ("plain", "from", "to")],
    ids=["service-messages-first", "membership-first", "as-seen-live"],
)
def test_group_upgraded_during_install(updates, app, fake, row_name):
    admin = Admin(fake, "group")
    try:
        group = _protect_as_plain_member(admin)
        a.settle(fake)
        before = admin.count()
        supergroup = _promote(fake, admin, group, updates)
        _upgraded_end_state(fake, admin, group, supergroup, before)
    finally:
        admin.write(row_name)


def test_card_sent_before_the_upgrade_still_admits(app, fake, row_name):
    """The Approve button of an old card names the old chat id."""
    admin = Admin(fake, "group")
    try:
        group, _, link = admin.install(a.rights_for("supergroup"))
        community = _community(fake, admin, group, link)
        device = a.Device()
        a.join_by_api(community, device)
        a.settle(fake)
        since = len(fake.messages(admin.user))
        held, answer = a.join_by_api(community, device, first_name="Sam")
        a.assert_outcome(community, held, "HOLD", f"R6 ({answer})", since=since)

        supergroup = _promote(fake, admin, group, ("to", "from", "member"))
        admin.says("It is still protected", after=since)
        a.settle(fake)
        before = admin.count()
        admin.note("taps Approve on the card sent before the upgrade")
        fake.press(admin.user, f"permit_{group}_{held}", chat_id=admin.user)
        a.settle(fake, quiet=1.5)
        said = [m.text for m in fake.messages(admin.user)[before:]]
        status = fake.member(supergroup, held)["status"]
        assert status == "member", (
            f"Approve on the old card did not admit in the new chat: status={status}, "
            f"the admin read {said}"
        )
    finally:
        admin.write(row_name)


def test_missed_migrate_message(app, fake, row_name):
    """Nothing announces the upgrade; the refused call to the old id is the only word."""
    admin = Admin(fake, "group")
    try:
        group = _protect_as_plain_member(admin)
        a.settle(fake)
        before = admin.count()
        supergroup = _promote(fake, admin, group, ())
        admin.command("/setup")
        _upgraded_end_state(fake, admin, group, supergroup, before)
        refused = [c for c in fake.calls() if c.get("rule_id") == "chat.upgraded"]
        assert refused, "no call named the old id, so this row proved nothing"
    finally:
        admin.write(row_name)
