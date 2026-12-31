# Singulr for Telegram admins

**Stop repeat scammers before their first message.**

You ban a fake support agent. Tomorrow they try again with a new Telegram account. Singulr can link that request to the earlier ban and block it before they get back in.

Routine requests clear automatically. When a case needs your judgment, you get the reason and two buttons right in Telegram. **Approve** or **Deny & Ban**.

For example, someone returning with a banned browser can be refused. Someone using a device that only resembles a banned one may need review. A shared network alone does not prove identity. Leaving a group voluntarily is safe. An admin kick counts as a ban.

## Protect your first group

1. Open [@singulr_bot](https://t.me/singulr_bot) and tap **Start**.
2. Add Singulr as an administrator. Enable **Invite Users via Link** and, for groups, **Ban Users**.
3. Choose **Protect this chat**. Protection starts immediately. Send `/security` privately to customize the defaults.
4. Share the approval-required link. Revoke direct links or require approval on them. Check public joining and member invitations too. Anyone admitted without a join request skips this check.
5. Optional — add the bot to a private staff group and choose **Alerts group** for decisions. Choose **Log chat** in a separate chat for records. The person linking chats must administer both. Without an alerts group, decisions go privately to the installer.

## Commands

Send commands privately unless a group option is listed.

| Command | What happens |
| --- | --- |
| `/setup` | See managed chats, finish an installation, get an invite link, edit saved settings or remove one install. In a group, an admin can send `/setup@singulr_bot` to open that group’s controls privately. |
| `/security` | Select the chat and walk through the security choices below. |
| `/held` | Show up to ten waiting requests. Also works in the linked Alerts group. Act on the cards, then run it again for more. |
| `/cancel` | Exit the security questions without saving. |
| `/help` | Reopen the installation and command guide. |
| `/readme` | What Singulr does for you, in short. |
| `/reset` | Review all listed installs and confirm removal. To remove only one, use `/setup`. |
| `/start` | Start the bot or retrieve a pending verification. |
| `/verify` | Retrieve a verification link for a pending request. Request to join first. |
| `/appeal` | Ask for a ban review. Moderators can choose **Unban** or **Keep ban**. |
| `/reverify <numeric user ID>` | Configured bot operator only. Require another check for a known profile. Ask the member to send `/verify` separately. |
| `/dashboard` | Configured bot operator only. Shows the chats the bot serves, the latest actions in each and each chat's full log, in a private chat. |

## Choose how cautious to be

**Open** admits more people with a staff warning. **Balanced** holds stronger signals, such as two accounts in one browser or a rare device resembling a banned one. **Strict** also holds common device similarities and networks used by someone banned in the past week. A hold gives admins a decision. It does not create a ban.

**Ban sharing** lets participating communities warn one another. Choose **Keep my bans private** to receive warnings without contributing your bans.

**Name checks** look for impersonation. Where configured, toggle the outside risk service and choose which listed profile categories to hold. Options include impersonation, bot abuse, scam fraud, spam and raid coordination.

**Automation** always goes to review. Press **Continue**, then **Confirm** to save or **Start over** to revise.

## Read the buttons before acting

**Approve** admits the applicant. **Deny & Ban** also blocks future attempts. **Decline**, when shown, rejects just this request. **Let in without a check** bypasses verification. Telegram administrator permissions are managed in the group’s **Administrators** menu.
