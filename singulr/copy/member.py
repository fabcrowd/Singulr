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
APPEAL_HINT = "If you think this is a mistake, send /appeal to me in a private chat."
RESTRICTED_DM = f"This verification could not be completed. {APPEAL_HINT}"
CHAT_UNAVAILABLE_DM = "Your request to join could not be completed."
JOIN_DM_TEMPLATE = "Finish joining **{channel_name}**:\n\n[Complete verification]({verify_url})"
