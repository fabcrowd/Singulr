"""Suite B: an admin installs the bot by reading only what the bot says.

Every bot message of the journey goes to cache/e2e/admin_install_transcript.txt. The first
joiner comes through the invite link the bot made.
"""

from __future__ import annotations

import pytest

import actions as a
import report

pytestmark = pytest.mark.e2e

WIZARD = ("Balanced", "Share my bans", "Continue", "Hold them", "Confirm")
TITLE = "Harbor Readers"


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

    def add_bot(self, chat_type: str, title: str, rights: tuple[str, ...], **chat_options) -> int:
        chat = self.fake.create_chat(chat_type, title, owner_id=self.user, **chat_options)
        self.chats[chat] = title
        self.note(f"adds the bot to the {chat_type} {title!r} with rights {list(rights)}")
        self.fake.set_bot(chat, by_user_id=self.user, rights=rights)
        return chat

    def install(self, rights: tuple[str, ...], *, wizard: bool, **chat_options):
        """Follow the bot to the end; return (protected chat, alerts chat, invite link)."""
        before = self.command("/start")
        guide = self.says("Install Singulr", after=before)
        assert "Add " in guide and "Protected channel" in guide, guide

        before = self.count()
        protected = self.add_bot(self.chat_type, TITLE, rights, **chat_options)
        self.says("What role should this chat play?", after=before)
        before = self.tap("Protected channel")
        step = self.says("registered as your protected channel", after=before)
        assert "Admin alerts group" in step and "add me" in step, f"no next step: {step!r}"

        before = self.count()
        alerts = self.add_bot("supergroup", "Harbor Staff", ())
        self.says("Harbor Staff", after=before)
        before = self.tap("Admin alerts group")
        step = self.says("set as Admin alerts group", after=before)
        assert "Log chat" in step and "add me" in step, f"no next step: {step!r}"

        before = self.count()
        self.add_bot("channel", "Harbor Audit", ("can_post_messages",))
        self.says("Harbor Audit", after=before)
        before = self.tap("Log chat")
        done = self.says("set as Log chat", after=before)
        assert "Setup complete" in done and "I make your invite link" in done, done
        assert "next message" in done, done
        self.says("Step 1 of", after=before)

        if wizard:
            for label in WIZARD:
                self.tap(label)
            self.says("Security settings saved")
        else:
            self.command("/setup")
            self.tap("Get invite link")
        link = None
        if "can_invite_users" in rights:
            link = a.invite_link(self.fake, self.user)
        else:
            self.says("I could not make the invite link")
        self.record()
        return protected, alerts, link

    def write(self, row: str) -> None:
        self.record()
        folder = report.CACHE / "transcripts"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{row}.txt").write_text(
            f"=== {row} ===\n" + "\n".join(self.lines) + "\n", encoding="utf-8"
        )


def _join_is_admitted(fake, admin: Admin, protected: int, alerts: int, link: str) -> None:
    community = a.Community(
        fake, admin.chat_type, TITLE, admin.user, protected, alerts, invite=link
    )
    before = admin.count()
    user, answer = a.join_by_api(community)
    assert answer.decision == "approve", answer
    a.assert_outcome(community, user, "ADMIT", "the first joiner after install")
    assert admin.count() == before, "the admin's DM got a message for a join"


@pytest.mark.parametrize("wizard", [True, False], ids=["balanced-wizard", "no-wizard"])
@pytest.mark.parametrize("chat_type", ["supergroup", "channel"])
def test_admin_installs(chat_type, wizard, app, fake, row_name):
    admin = Admin(fake, chat_type)
    try:
        protected, alerts, link = admin.install(a.rights_for(chat_type), wizard=wizard)
        assert not [t for t in admin.heard if "Warning:" in t or "I am missing" in t], admin.heard
        _join_is_admitted(fake, admin, protected, alerts, link)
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
        protected, alerts, _ = admin.install(rights, wizard=True)
        # The install guide lists the rights for everyone; a report has to be its own message.
        reports = [
            t for t in admin.heard
            if "I am missing" in t and words in t.lower() and TITLE in t
        ]
        assert reports, f"added without {right} and no message said so: {admin.heard}"
        admin.note(f"turns on {right}")
        fake.set_bot(protected, by_user_id=admin.user, rights=a.rights_for(chat_type))
        before = admin.command("/setup")
        status = admin.says("Setup complete", after=before)
        assert "I am missing" not in status, status
        before = admin.tap("Get invite link")
        admin.says("Here is the invite link", after=before)
        _join_is_admitted(fake, admin, protected, alerts, a.invite_link(fake, admin.user, before))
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
        admin.install(a.rights_for(chat_type), wizard=True, **options)
        if words:
            warning = admin.says("Warning:")
            assert words in warning and "@harbor_public" in warning, warning
        else:
            # A later command is answered only after the link and any warning are out.
            before = admin.command("/help")
            admin.says("Other commands", after=before)
        warnings = [t for t in admin.heard if "Warning:" in t]
        assert len(warnings) == (1 if words else 0), warnings
    finally:
        admin.write(row_name)


def test_right_turned_off_later_is_reported(app, fake, row_name):
    admin = Admin(fake, "supergroup")
    try:
        protected, _, _ = admin.install(a.rights_for("supergroup"), wizard=True)
        before = admin.count()
        admin.note("turns off Invite Users for the bot")
        fake.set_bot(protected, by_user_id=admin.user,
                     rights=("can_restrict_members", "can_delete_messages"))
        told = admin.says("I am missing", after=before)
        assert "Invite Users" in told and TITLE in told, told
    finally:
        admin.write(row_name)
