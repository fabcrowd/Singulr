"""Member-facing Telegram and web copy for the verify journey."""

from __future__ import annotations

ACCOUNT_RESTRICTED = "Account restricted"
UNDER_REVIEW_TITLE = "Verification under review"
UNDER_REVIEW_BODY = (
    "Verification under review — once completed, you will receive a notification in Telegram DMs."
)
PENDING_DM = (
    "Verification under review — once completed, you will receive a notification in Telegram DMs."
)
APPROVE_DM = "You're in! Tap below to open the channel."
# Sent before a join request is approved, so they promise nothing.
PASSED_DM = "You passed the check."
ADMIN_APPROVED_DM = "An admin approved your request."
ADMIT_FAILED_DM = "I could not let you in yet. The admins have been told and will sort it out."
REQUEST_GONE_DM = "Your request to join is no longer open. Ask to join the chat again."
APPEAL_HINT = "If you think this is a mistake, send /appeal to me in a private chat."
RESTRICTED_DM = f"This verification could not be completed. {APPEAL_HINT}"
BANNED_DM = f"You are banned from this chat, so I cannot send you a link. {APPEAL_HINT}"
# For /start with nothing waiting: the ban may be in another chat than the one they mean.
BANNED_IN_DM = (
    "You are banned from {chats}, so I cannot send you a link to join there. "
    f"{APPEAL_HINT}\n"
    "Other chats are joined through their own invite link: open it and tap Request to join."
)
BANNED_NO_CHAT_DM = f"You are banned, so I cannot send you a link. {APPEAL_HINT}"
CHAT_UNAVAILABLE_DM = "Your request to join could not be completed."
JOIN_DM_TEMPLATE = "Finish joining **{channel_name}**:\n\n[Complete verification]({verify_url})"
