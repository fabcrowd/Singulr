"""Shared copy for private onboarding and the admin reference."""

from singulr.config import get_settings

PROTECTION_EXPLAINED = (
    "🛡 Stop repeat scammers before their first message.\n\n"
    "You ban a fake support agent. Tomorrow they try again with a new Telegram account. "
    "Singulr can link that request to the earlier ban and block it before they get back in.\n\n"
    "Routine requests clear automatically. When a case needs your judgment, "
    "you get the reason and two buttons right in Telegram.\n\n"
    "✅ Approve     🚫 Deny & Ban"
)

ADMIN_README = """📖 What Singulr does for you

Singulr helps keep people you banned from coming back on a new account.

• It checks every join request. The person ticks one box and taps Verify on a short page. Most are let in within seconds, with nothing for you to do.
• It recognizes a return. A request that matches someone you banned, by account, browser, or device and network, is refused, or held for you when the match could be someone else.
• It asks you when it is unsure. You get one card with the reason and buttons to ✅ Approve or 🚫 Deny & Ban.
• It bans only on an earlier ban. Nobody is banned for being new or for leaving and coming back. Removing someone yourself counts as a ban.
• It keeps a record. Every ban and every held request reaches your alerts chat, your log chat or you in private, with its reason. A banned person can ask you to look again with /appeal.

Two limits: it checks people who ask to join through your invite link, so anyone who joins another way skips the check. And someone on a new account, a new device and a new network can still get through.

Send /help for setup steps and commands."""


def admin_guide() -> str:
    settings = get_settings()
    sharing = {"off": "network off", "read": "bans private", "read_write": "bans shared"}
    names = "on" if settings.default_social_profiling_enabled else "off"
    return f"""Admin guide · Save this message

Starting settings · {settings.default_security_preset.title()}, {sharing[settings.default_network_registry_mode]}, name checks {names}, outside risk service off.

Protection starts immediately. Send /security here, choose your chat if asked and review these five steps before sharing the link.

1 · Choose a level
Open — admit more people with a warning to staff.
Balanced — hold stronger signals, such as a second account in the same browser or an unusual device resembling a banned one.
Strict — also hold common device similarities and networks used by someone banned this week.
All levels refuse banned accounts and strong matches to earlier bans. Leaving voluntarily is safe. An admin kick counts as a ban.

2 · Choose who gets warnings
Share my bans — warn other participating communities.
Keep my bans private — receive warnings without sharing your bans.

3 · Check profiles
Name checks — turn impersonation checks on or off. With checks on, you may see these options if configured.
• Outside risk service — toggle an additional external check.
• Tap Impersonation, Bot Abuse, Scam Fraud, Spam or Raid Coordination. A tick means a listed profile is held for review.

4 · Automation
Automated browsers and typing scripts always go to review. Tap Continue.

5 · Save
Confirm saves your choices. Start over revisits the questions. /cancel exits without saving.

Other commands · send privately
• /setup — see settings, get an invite link or remove one chat. Send it inside a group to open just that setup privately. Use Configure security to change its rules. Change Telegram permissions in the group's Administrators menu.
• /held — review up to 10 waiting requests at a time. Decline turns down this request. Ban blocks future attempts. Let in without a check bypasses verification.
• /help — reopen this guide.
• /readme — what Singulr does for you, in short.
• /reset — review and confirm removal of all listed installs. Use /setup for just one.

Staff chats
Add me to a private staff chat. Choose Alerts group for decisions or Log chat for records. Select the protected chat if asked. Without an Alerts group, decisions come to the installer privately.

Member commands
• /start or /verify — get a verification link for a pending request.
• /appeal — banned by mistake? Ask the admins to look again

Bot operator only
• /reverify <user ID> — require another check. Ask the member to send /verify.

Revoke direct links or require approval. Check public joining and member invitations too. Share only the invite link with members."""
