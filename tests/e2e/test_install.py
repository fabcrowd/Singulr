"""Suite B: an admin installs the bot by reading only what the bot says.

Every bot message of the journey goes to cache/e2e/admin_install_transcript.txt.
"""

from __future__ import annotations

import pytest

import actions as a
import report

pytestmark = pytest.mark.e2e

WIZARD = (  # (words in the question, label of the button the admin picks)
    ("question 1 of", "Balanced"),
    ("question 2 of", "Auto-deny high matches only"),
    ("question 3 of", "Admin channel"),
    ("question 4 of", "Read + share"),
    ("question 5 of", "Done"),
    ("question 6 of", "Done"),
    ("question 7 of", "Continue"),
    ("question 8 of", "Pending review"),
    ("Confirm security settings", "Confirm"),
)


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
        before = len(self.fake.messages(self.user))
        self.fake.press(self.user, data, chat_id=self.user)
        return before

    def command(self, text: str) -> int:
        self.note(f"sends {text}")
        before = len(self.fake.messages(self.user))
        self.fake.send(self.user, text)
        return before

    def add_bot(self, chat_type: str, title: str, rights: tuple[str, ...]) -> int:
        chat = self.fake.create_chat(chat_type, title, owner_id=self.user)
        self.chats[chat] = title
        self.note(f"adds the bot to the {chat_type} {title!r} with rights {list(rights)}")
        self.fake.set_bot(chat, by_user_id=self.user, rights=rights)
        return chat

    def install(self, rights: tuple[str, ...], *, wizard: bool) -> tuple[int, int]:
        """Follow the bot to the end; return (protected chat, alerts chat)."""
        before = self.command("/start")
        guide = self.says("Install Singulr", after=before)
        assert "Add " in guide and "Protected channel" in guide, guide

        before = len(self.fake.messages(self.user))
        protected = self.add_bot(self.chat_type, "Harbor Readers", rights)
        self.says("What role should this chat play?", after=before)
        before = self.tap("Protected channel")
        step = self.says("registered as your protected channel", after=before)
        assert "Admin alerts group" in step and "add me" in step, f"no next step: {step!r}"

        before = len(self.fake.messages(self.user))
        alerts = self.add_bot("supergroup", "Harbor Staff", ())
        self.says("Harbor Staff", after=before)
        before = self.tap("Admin alerts group")
        step = self.says("set as Admin alerts group", after=before)
        assert "Log chat" in step and "add me" in step, f"no next step: {step!r}"

        before = len(self.fake.messages(self.user))
        self.add_bot("channel", "Harbor Audit", ("can_post_messages",))
        self.says("Harbor Audit", after=before)
        before = self.tap("Log chat")
        done = self.says("set as Log chat", after=before)
        assert "Setup complete" in done and "Request admin approval" in done, done
        assert "next message" in done, done
        first = self.says("question 1 of", after=before)
        assert "Choose a security preset" in first

        if wizard:
            for question, label in WIZARD:
                self.fake.wait_for(
                    f"the question {question!r}",
                    lambda q=question: any(q in m.text for m in self.fake.messages(self.user)),
                )
                self.record()
                self.tap(label)
            saved = self.fake.wait_for_message(self.user, "Security settings saved")
            assert "New join verifications" in saved.text
            before = self.command("/setup")
            assert "Setup complete" in self.says("Setup complete", after=before)
        self.record()
        return protected, alerts

    def write(self, row: str) -> None:
        self.record()
        folder = report.CACHE / "transcripts"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{row}.txt").write_text(
            f"=== {row} ===\n" + "\n".join(self.lines) + "\n", encoding="utf-8"
        )


def _join_is_admitted(fake, admin: Admin, protected: int, alerts: int) -> None:
    community = a.Community(fake, admin.chat_type, "Harbor Readers", admin.user, protected, alerts)
    before = len(fake.messages(admin.user))
    user, answer = a.join_by_api(community)
    assert answer.decision == "approve", answer
    a.assert_outcome(community, user, "ADMIT", "the first joiner after install")
    assert len(fake.messages(admin.user)) == before, "the admin's DM got a message for a join"


@pytest.mark.parametrize("wizard", [True, False], ids=["balanced-wizard", "no-wizard"])
@pytest.mark.parametrize("chat_type", ["supergroup", "channel"])
def test_admin_installs(chat_type, wizard, app, fake, row_name):
    admin = Admin(fake, chat_type)
    try:
        protected, alerts = admin.install(a.rights_for(chat_type), wizard=wizard)
        _join_is_admitted(fake, admin, protected, alerts)
    finally:
        admin.write(row_name)


@pytest.mark.parametrize(
    ("chat_type", "right", "words"),
    [
        ("supergroup", "can_invite_users", "invite users"),
        ("channel", "can_invite_users", "invite users"),
        ("supergroup", "can_restrict_members", "restrict"),
    ],
    ids=["supergroup-no-invite", "channel-no-invite", "supergroup-no-restrict"],
)
def test_missing_right_is_reported(chat_type, right, words, app, fake, row_name):
    admin = Admin(fake, chat_type)
    rights = tuple(r for r in a.rights_for(chat_type) if r != right)
    try:
        protected, _ = admin.install(rights, wizard=True)
        # The install guide lists the rights for everyone; a report has to be its own message.
        reports = [
            t for t in admin.heard
            if words in t.lower() and "Install Singulr on your channel" not in t
        ]
        user = a.new_user(fake)
        delivered = fake.request_to_join(protected, user)
        assert reports, (
            f"the bot was added without {right} and no message said so. The admin was told "
            f"'Setup complete'. A join request then reaches the bot: {delivered}."
        )
    finally:
        admin.write(row_name)
